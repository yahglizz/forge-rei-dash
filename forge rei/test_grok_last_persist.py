#!/usr/bin/env python3
"""Self-check: daycare_llm persists the per-bot last ask so the status card survives a restart.

    python3 test_grok_last_persist.py     # exit 1 on failure
"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

os.environ["FORGE_SLACK"] = "0"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import daycare_llm as dl  # noqa: E402
import forge_atomic  # noqa: E402
import grokbot_status as g  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="grok-last-"))
F = TMP / "grok_last.json"


def restart():
    """Simulate a service restart: memory gone, disk copy not yet loaded."""
    dl._LAST.clear()
    dl._PERSISTED = None
    dl._FLUSHED["at"] = 0.0


def ask(bot, ok, raw=None):
    with mock.patch.object(dl, "_grok_ask_raw", **({"return_value": "hi"} if ok else {"side_effect": raw or RuntimeError("boom")})):
        try:
            dl._grok_ask("s", "u", bot)
        except Exception:  # noqa: BLE001
            pass


with mock.patch.object(dl, "LAST_FILE", F):
    # 0. under test the live marcus_state is never the target
    live = Path(dl.__file__).resolve().parent / "marcus_state" / "grok_last.json"
    assert forge_atomic.guard_state_path(live) != live
    print("ok   guard_state_path redirects the live grok_last.json under test")

    # 1. write -> restart -> loaded with persisted flag
    restart()
    ask("parents", True)
    assert json.loads(F.read_text())["parents"]["ok"] is True
    t = dl._LAST["parents"]["t"]
    restart()
    assert dl.last() == {}, "health() input is memory only"
    p = dl.last_persisted()["parents"]
    assert p["ok"] is True and p["t"] == t and p["persisted"] is True and p["ageSec"] >= 0 and isinstance(p["ms"], int), p
    print("ok   write, restart, reload: lastAt/lastOk kept, persisted flag set")

    # 2. status card shows it, but grok.ok comes from live probes + in-memory asks only
    with mock.patch.dict(os.environ, {"FORGE_DAYCARE_LLM": "grok", "FORGE_DAYCARE_FALLBACK": "none", "FORGE_GROK_BOTS": "parents"}), \
            mock.patch.object(dl, "_key", return_value=None), mock.patch.dict(dl._PROBES, clear=True), \
            mock.patch.object(dl, "_probe", return_value=(True, "ok")):
        restart()
        ask("owner", False)                       # a persisted failure, then a restart
        restart()
        g._CACHE.update(at=0.0, val=None)
        s = g.status(fresh=True)
        by = {b["id"]: b for b in s["bots"]}
        assert by["owner"]["lastOk"] is False and by["owner"]["persisted"] is True and by["owner"]["lastAt"], by["owner"]
        assert by["parents"]["lastOk"] is True and by["parents"]["persisted"] is True
        assert by["brief"]["lastOk"] is None and by["brief"]["persisted"] is False and by["brief"]["ageSec"] is None
        assert s["grok"]["ok"] is True and "last ask failed" not in s["grok"]["detail"], s["grok"]   # stale failure is not an outage
        ask("parents", True)                      # a fresh in-memory ask wins over the disk copy
        by = {b["id"]: b for b in g.status(fresh=True)["bots"]}
        assert by["parents"]["persisted"] is False and by["owner"]["persisted"] is True
    print("ok   status fills lastAt/lastOk/lastErr from disk; stale failure never counts as an outage")

    # 3. a flip failure<->success flushes at once, a same-result ask inside 5 s does not
    restart()
    ask("parents", True)
    ask("parents", True)
    ask("parents", False)
    assert json.loads(F.read_text())["parents"]["ok"] is False, "success -> failure flushed"
    ask("parents", False)
    assert json.loads(F.read_text())["parents"]["t"] < dl._LAST["parents"]["t"], "same result inside 5 s is throttled"
    ask("parents", True)
    assert json.loads(F.read_text())["parents"]["ok"] is True, "failure -> success flushed"
    print("ok   flip flushes immediately, repeat inside 5 s is throttled")

    # 4. other bots survive a rewrite; err is capped and scrubbed of phone/email
    restart()
    F.write_text(json.dumps({"revive": {"t": 5.0, "ok": True, "err": "", "ms": 9}}))
    ask("ads", False, RuntimeError("reply to +1 215 555 0100 or a@b.com " + "x" * 300))
    d = json.loads(F.read_text())
    assert d["revive"]["ok"] is True and "ads" in d
    assert len(d["ads"]["err"]) <= 120 and "555" not in d["ads"]["err"] and "a@b.com" not in d["ads"]["err"], d["ads"]
    print("ok   other bots kept, err capped at 120 and scrubbed")

    # 5. corrupt, missing, odd-shaped file -> no crash
    for body in (None, "{not json", "[1,2]", json.dumps({"a": 1, "b": {"t": "x", "ok": True}, "c": {"t": 1.0, "ok": True}})):
        restart()
        F.unlink(missing_ok=True)
        if body is not None:
            F.write_text(body)
        got = dl.last_persisted()
        assert set(got) <= {"c"}, got
        ask("parents", True)
    print("ok   missing/corrupt/odd file never crashes; bad rows dropped")

    # 6. a write failure never raises into the ask path
    restart()
    with mock.patch.object(forge_atomic, "atomic_write_json", side_effect=OSError("disk full")):
        ask("parents", True)
        assert dl._LAST["parents"]["ok"] is True
        assert dl._record("owner", False, "x", 1) is None
    with mock.patch.object(dl, "_grok_ask_raw", return_value="reply"), \
            mock.patch.object(forge_atomic, "atomic_write_json", side_effect=OSError("disk full")):
        assert dl._grok_ask("s", "u", "parents") == "reply"
    print("ok   write failure swallowed; the reply still returns")

# 7. default LAST_FILE (not patched): the write lands in the test temp dir, never in the live marcus_state
before = live.exists()
restart()
ask("parents", True)
assert live.exists() == before and not before, "live marcus_state/grok_last.json must not be created by a test"
assert forge_atomic.guard_state_path(live).exists()
print("ok   unpatched default path is redirected to the test temp dir")
print("OK — grok last persist")
