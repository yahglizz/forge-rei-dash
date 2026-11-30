"""Daycare audit + Orion review: metrics from synthetic stores, Unknown when a store is missing, no names or
phones in the output, flags ranked with a valid fix_tier, the review keeps tiers and falls back when Grok
raises, the route returns JSON, FORGE_DAYCARE_AUDIT=0 turns it off, the 8 AM Slack block. No network.
Run: python3 test_daycare_audit.py"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("FORGE_SLACK_CONFIG_DIR", tempfile.mkdtemp(prefix="slack_cfg_"))
import daycare_audit  # noqa: E402
import daycare_llm  # noqa: E402
import mission_control_agent  # noqa: E402

NOW = 1794490200.0
MS = NOW * 1000
H = 3600 * 1000


def draft(i, inbound_ago_h, speed_s, status="pending", center="921 N 18th", brand="A Touch of Blessings", **kw):
    t = MS - inbound_ago_h * H
    return {"contactId": f"c{i}", "parentName": "Tanya Smith", "inboundText": "call me 215-555-0199",
            "draft": "Hi Tanya", "center": center, "brand": brand, "inboundAt": t,
            "createdAt": t + speed_s * 1000, "status": status, **kw}


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        drafts = {
            "a": draft("a", 1, 60),
            "b": draft("b", 5, 120),                                     # pending 5 h -> owner flag
            "c": draft("c", 2, 1800, status="sent", closedAt=MS - H),     # approved
            "d": draft("d", 3, 900, status="sent", edited=True, closedAt=MS - H),
            "e": draft("e", 3, 30, status="dismissed", closedAt=MS - H),
            "f": draft("f", 2, 40, status="sent", edited=True, closedAt=MS - H, center="", brand="A Mother's Touch"),
            "old": draft("old", 24 * 9, 10, status="sent", closedAt=MS - 9 * 24 * H),
        }
        (d / "r.json").write_text(json.dumps({"drafts": drafts, "lastRunAt": MS - 60000}))
        card = {"opportunityId": "opp1", "contactId": "x", "name": "Kid Name", "stageName": "Tour Scheduled",
                "status": "open", "updatedAt": MS - 10 * 24 * H, "center": "loc-921-n-18th"}
        fresh = dict(card, opportunityId="opp2", updatedAt=MS - H)
        done = dict(card, opportunityId="opp3", stageName="Enrolled")
        (d / "p.json").write_text(json.dumps({"fetchedAt": MS, "cards": [card, fresh, done]}))
        self.p = [mock.patch.object(daycare_audit, "REPLIES", d / "r.json"),
                  mock.patch.object(daycare_audit, "PIPE", d / "p.json"),
                  mock.patch.object(daycare_audit, "PIPE_AMT", d / "missing.json"),
                  mock.patch.object(daycare_audit, "OUT", d / "audit.json"),
                  mock.patch.object(daycare_llm, "_EVENTS", [
                      {"t": NOW - 60, "kind": "fallback", "reason": "NoFallback: TimeoutError", "bot": "parents"}]),
                  mock.patch.object(daycare_llm, "_LAST", {"parents": {"t": NOW - 60, "ok": False, "err": "x"}}),
                  mock.patch.dict(os.environ, {"FORGE_DAYCARE_LLM": "grok", "FORGE_DAYCARE_AUDIT": "1"})]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in reversed(self.p):
            x.stop()
        self.tmp.cleanup()

    def test_metrics_math(self):
        a = daycare_audit.build(NOW)
        r = a["replies"]
        self.assertEqual(r["speed24h"]["all"], {"n": 6, "median": 90, "p90": 1800})   # 30,40,60,120,900,1800
        self.assertEqual(r["speed7d"]["all"]["n"], 6)
        self.assertEqual(r["awaiting"]["count"], 2)
        self.assertEqual(r["awaiting"]["oldestSec"], 5 * 3600 - 120)
        self.assertEqual(r["owner24h"]["921 N 18th"], {"approved": 1, "edited": 1, "rejected": 1, "auto": 0})
        self.assertEqual(r["owner24h"]["amt"]["edited"], 1)                       # AMT kept apart
        self.assertEqual([f["id"] for f in a["stuckAtob"]["families"]], ["opp1"])
        self.assertEqual(a["grok"]["outages24h"], 1)

    def test_unknown_when_store_missing(self):
        import grok_actions
        with mock.patch.object(daycare_audit, "REPLIES", Path(self.tmp.name) / "nope.json"), \
                mock.patch.object(grok_actions, "conf_rows", side_effect=OSError("gone")):
            a = daycare_audit.build(NOW)
        self.assertEqual(a["replies"]["value"], "Unknown")
        self.assertEqual(a["stuckAmt"]["value"], "Unknown")
        self.assertEqual(a["botActions"]["value"], "Unknown")
        self.assertIn("replies_store", [f["id"] for f in a["flags"]])

    def test_bot_actions_ran_vs_asked(self):
        import grok_actions
        rows = [{"t": NOW, "ran": True, "asked": False}, {"t": NOW, "ran": False, "asked": True},
                {"t": NOW, "ran": False, "asked": True}]
        with mock.patch.object(grok_actions, "conf_rows", lambda since: rows):
            b = daycare_audit.build(NOW)["botActions"]
        self.assertEqual((b["rows"], b["ran"], b["askedOwner"], b["neither"]), (3, 1, 2, 0))

    def test_no_names_or_phones(self):
        out = json.dumps(daycare_audit.build(NOW))
        for bad in ("Tanya", "Kid Name", "215-555", "Hi Tanya"):
            self.assertNotIn(bad, out)

    def test_flags_ranked_and_tiered(self):
        f = daycare_audit.build(NOW)["flags"]
        self.assertEqual([x["sev"] for x in f], sorted((x["sev"] for x in f), reverse=True))
        self.assertTrue(all(x["fix_tier"] in daycare_audit.TIERS for x in f))
        ids = {x["id"]: x for x in f}
        self.assertEqual(ids["grok_down"]["fix_tier"], "haiku")
        self.assertTrue(ids["drafts_waiting"]["owner_tap"])
        self.assertEqual(ids["slow_drafts"]["fix_tier"], "haiku")
        self.assertEqual(ids["draft_quality"]["fix_tier"], "sonnet")
        self.assertEqual(ids["stuckAtob"]["fix_tier"], "owner")

    def test_review_keeps_tiers_and_never_claude(self):
        a = daycare_audit.build(NOW)
        with mock.patch("review_agent._claude", side_effect=AssertionError("Claude called")):
            r = mission_control_agent.review_daycare(a)
        self.assertTrue(0 <= r["score"] <= 100)
        self.assertLessEqual(len(r["verdict"]), 5)
        self.assertLessEqual(len(r["fixes"]), 3)
        self.assertEqual([x["fix_tier"] for x in r["fixes"]], [x["fix_tier"] for x in a["flags"][:3]])
        self.assertTrue(r["needs_owner"])

    def test_review_fallback_when_grok_raises(self):
        a = daycare_audit.build(NOW)
        with mock.patch.object(daycare_llm, "_LAST", {}), \
                mock.patch.object(daycare_llm, "_grok_ask", side_effect=TimeoutError("x")), \
                mock.patch("review_agent._claude", side_effect=AssertionError("Claude called")):
            r = mission_control_agent.review_daycare(a, polish=True)
        self.assertEqual(r["source"], "code")
        self.assertIn("TimeoutError", r["note"])
        with mock.patch.object(daycare_llm, "_LAST", {}), \
                mock.patch.object(daycare_llm, "_grok_ask", return_value="Line one\nLine two"):
            r = mission_control_agent.review_daycare(a, polish=True)
        self.assertEqual((r["source"], r["verdict"]), ("grok", ["Line one", "Line two"]))

    def test_route_json_and_off_switch(self):
        real = daycare_audit.build
        with mock.patch.object(daycare_audit, "build", lambda now=None: real(NOW)):
            res = daycare_audit.api({})
        json.dumps(res)
        self.assertTrue(res["enabled"])
        self.assertIn("score", res["review"])
        self.assertEqual(daycare_audit.latest()["review"]["score"], res["review"]["score"])
        with mock.patch.dict(os.environ, {"FORGE_DAYCARE_AUDIT": "0"}):
            self.assertEqual(daycare_audit.api({}), {"ok": True, "enabled": False})
            import slack_briefs
            self.assertEqual(slack_briefs.audit_block(NOW), "")

    def test_audit_served_through_real_do_get(self):
        # Regression: do_GET sends every /api/daycare/ path to _handle_daycare_get, whose allowlist once
        # lacked /api/daycare/audit (404 on the box). Real Handler over real loopback HTTP.
        import http.client
        import threading
        from http.server import ThreadingHTTPServer
        os.environ.setdefault("FORGE_MARCUS", "0")
        import connector
        real = daycare_audit.build
        srv = ThreadingHTTPServer(("127.0.0.1", 0), connector.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with mock.patch.object(daycare_audit, "build", lambda now=None: real(NOW)), \
                    mock.patch.object(connector.Handler, "_daycare_resolve_session", lambda self, sid: (None, None)):
                def get(path):
                    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=15)
                    c.request("GET", path, headers={"X-Forwarded-Proto": "https"})   # loopback + https = secure
                    r = c.getresponse()
                    out = (r.status, r.getheader("Cache-Control"), json.loads(r.read()))
                    c.close()
                    return out
                st, cc, body = get("/api/daycare/audit")
                self.assertEqual(st, 200, body)
                self.assertTrue(body["ok"] and body["enabled"])
                self.assertIn("score", body["review"])
                self.assertIn("replies", body["audit"])
                self.assertEqual(cc, "no-store")
                with mock.patch.dict(os.environ, {"FORGE_DAYCARE_AUDIT": "0"}):
                    self.assertEqual(get("/api/daycare/audit")[::2], (200, {"ok": True, "enabled": False}))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_slack_block_is_code_only(self):
        import slack_briefs
        with mock.patch.object(daycare_llm, "_grok_ask", side_effect=AssertionError("Grok called")), \
                mock.patch("review_agent._claude", side_effect=AssertionError("Claude called")):
            blk = slack_briefs.audit_block(NOW)
        self.assertIn("Orion daycare audit", blk)
        self.assertIn("Needs you", blk)
        self.assertNotIn("Tanya", blk)


if __name__ == "__main__":
    sys.exit(not unittest.main(exit=False).result.wasSuccessful())
