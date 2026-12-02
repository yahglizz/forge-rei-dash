"""Solomon brief side effects: no Claude competitor call in Grok mode; brief handoffs never ping wholesale.

Run: cd "forge rei" && python3 test_brief_broadcast.py   (exit 1 on failure). Hermetic: agent_bus.send,
telegram_io.send, agency_eco._daycare_competitor and agents_hub are stubbed; no network, no real send.
"""
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ["FORGE_UNDER_TEST"] = "1"
os.environ.setdefault("FORGE_MARCUS", "0")
sys.path.insert(0, str(Path(__file__).resolve().parent))

import agency_eco
import agent_bus
import daycare_context
import daycare_director as dd
import telegram_io as tg


class _SyncThread:
    def __init__(self, target=None, args=(), kwargs=None, **_):
        self.t, self.a, self.k = target, args, kwargs or {}

    def start(self):
        self.t(*self.a, **self.k)


class CompetitorTests(unittest.TestCase):
    def run_gather(self, mode):
        calls = []
        with mock.patch.dict(os.environ, {"FORGE_DAYCARE_LLM": mode}), \
             mock.patch.object(agency_eco, "_daycare_competitor", lambda ctx, key: calls.append(key) or {"status": "analyzed"}), \
             mock.patch.object(daycare_context, "context_block", lambda *a, **k: ""):
            out = dd.SolomonEngine._gather_competitor(None, "k")
        return out, calls

    def test_grok_mode_skips_claude(self):
        out, calls = self.run_gather("grok")
        self.assertEqual(calls, [])
        self.assertEqual(out["status"], "unavailable")
        self.assertIn("skipped: Grok-only mode", out["error"])

    def test_claude_and_shadow_still_call(self):
        for mode in ("claude", "shadow"):
            out, calls = self.run_gather(mode)
            self.assertEqual(calls, ["k"], mode)
            self.assertEqual(out, {"status": "analyzed"})


class HandoffRoutingTests(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.patches = [
            mock.patch.object(tg, "configured", lambda: True),
            mock.patch.object(tg, "_load", lambda: {}),
            mock.patch.object(tg, "_in_quiet_hours", lambda q: False),
            mock.patch.object(tg.threading, "Thread", _SyncThread),
            mock.patch.object(tg, "send", lambda text, buttons=None, **kw: self.sent.append((text, kw)) or {"ok": True}),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def test_solomon_brief_handoffs_do_not_ping(self):
        posted = []
        eng = mock.Mock(brief_count=1)
        brief = {"priorities": [1], "delegations": [
            {"role": "Ads", "task": "Call Jane Doe 215-555-0100 about her tour"},
            {"role": "Replies", "task": "Follow up with the Smith family"}]}
        with mock.patch.object(agent_bus, "send", lambda f, t, k, text, data=None: posted.append(
                {"id": "m1", "from": f, "to": t, "kind": k, "text": text, "data": data or {}}) or {"ok": True}):
            dd.SolomonEngine._broadcast_brief(eng, brief)
        handoffs = [m for m in posted if m["kind"] == "handoff"]
        self.assertEqual(len(handoffs), 2)          # still on the bus for visibility
        for m in posted:
            tg.on_bus_message(m)
        self.assertEqual(self.sent, [])             # nothing pinged any chat (wholesale or otherwise)

    def test_scout_to_marcus_handoff_still_pings_wholesale(self):
        tg.on_bus_message({"id": "m2", "from": "scout", "to": "marcus", "kind": "handoff",
                           "text": "Scout handed Seller A to Marcus", "data": {"convId": "c1"}})
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][1].get("business"), "wholesale")


class EcoTaskDedupeTests(unittest.TestCase):
    """_task_eco: one open Eco task per ~day no matter how the brief words it. Hub is stubbed."""
    P = "Daycare ads (from Solomon): "

    def run_tasks(self, rows, *tasks):
        sent = []
        import agents_hub
        with mock.patch.object(agents_hub, "_load", lambda: list(rows)), \
             mock.patch.object(agents_hub, "send_task", lambda a, t, note="", business=None: (
                 sent.append(t), rows.append({"agentId": a, "title": t, "status": "open",
                                              "createdAt": int(time.time() * 1000)}))[0] or {"ok": True}):
            for t in tasks:
                dd.SolomonEngine._task_eco(None, t)
        return sent

    def test_different_wording_same_day_one_task(self):
        sent = self.run_tasks([], "Boost the toddler-room ad", "Refresh creative for infant seats")
        self.assertEqual(len(sent), 1)

    def test_closed_or_old_task_does_not_block(self):
        now = int(time.time() * 1000)
        for row in ({"status": "done", "createdAt": now},
                    {"status": "open", "createdAt": now - 21 * 3600 * 1000}):
            rows = [{"agentId": "eco", "title": self.P + "old wording", **row}]
            self.assertEqual(len(self.run_tasks(rows, "new wording")), 1, row)

    def test_other_open_eco_task_does_not_block(self):
        rows = [{"agentId": "eco", "title": "Wholesale thing", "status": "open",
                 "createdAt": int(time.time() * 1000)}]
        self.assertEqual(len(self.run_tasks(rows, "new wording")), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
