#!/usr/bin/env python3
"""Self-check for grokbot_status.py. No network: Stripe/GHL/Telegram are mocked.

    python3 test_grokbot_status.py     # exit 1 on failure
"""
import json
import os
import sys
import time
import types
from unittest import mock

os.environ["FORGE_SLACK"] = "0"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import daycare_fees  # noqa: E402
import grokbot_status as g  # noqa: E402
import stripe_io  # noqa: E402
import telegram_io  # noqa: E402

KEY_A, KEY_B = "rk_live_ATOBSECRET1234567890", "rk_live_AMTSECRET1234567890"


def fresh():
    g._CACHE.update(at=0.0, val=None)
    g._ALERT["at"] = 0.0


# 1. every probe failing: status() still returns, never raises, no secrets
fresh()
sys.modules.pop("daycare_llm", None)
sys.modules["daycare_llm"] = None          # import raises ImportError -> "not installed"
boom = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom " + KEY_A))
stripe_io.key_for_location = boom
for name in ("_ghl", "_supabase", "_slack", "_brain", "_claude"):
    setattr(g, name, boom)
s = g.status(object(), fresh=True)
assert s["mode"] == "not installed" and s["grok"] == {"ok": False, "detail": "daycare_llm not installed"}, s
assert s["ghl"] is None and s["supabase"] is None and s["claude"] is None and s["stripe"]["atob"] is None, s
assert KEY_A not in json.dumps(s) and s["ts"]
print("ok   never raises with every probe failing; daycare_llm missing -> not installed")

# 2. ATOB and AMT reported separately (different keys, AMT fails)
fresh()
stripe_io.key_for_location = lambda loc: KEY_A if loc == daycare_fees.ATOB else KEY_B


def fake_req(method, path, params=None, key=None):
    assert method == "GET" and path == "/balance", (method, path)   # read-only, lightest call
    if key == KEY_B:
        raise stripe_io.StripeError(401, "Invalid API Key provided: " + KEY_B)
    return {}


stripe_io._req = fake_req
r = g._stripe()
assert r["atob"] is True and r["amt"] is False and "AMT" in r["detail"], r
assert KEY_A not in json.dumps(r)
print("ok   stripe ATOB/AMT separate (ATOB ok, AMT failing)")

# 3. shared key: one balance call, detail says AMT shares ATOB's key
fresh()
stripe_io.key_for_location = lambda loc: KEY_A
calls = []
stripe_io._req = lambda m, p, params=None, key=None: calls.append(p) or {}
r = g._stripe()
assert r["atob"] is True and r["amt"] is True and "shares" in r["detail"] and len(calls) == 1, (r, calls)
assert KEY_A not in json.dumps(r)
print("ok   shared AMT/ATOB key detected, one read call, reported in detail")

# 4. fake daycare_llm: health passes through; no secrets in the aggregate; 30 s cache
fresh()
fake = types.ModuleType("daycare_llm")
fake.mode = lambda: "shadow"
fake.fallback_on = lambda: True
grok = {"ok": False, "detail": "parents: host unreachable; owner: logged out; staff: ok",
        "bots": {"parents": False, "owner": False, "staff": True}}
fake.health = lambda: {"mode": "shadow", "grok": grok,
                       "claude": True, "fallback": "claude" if fake.fallback_on() else "none", "fallbacks_24h": 2}
fake.on_fallback = None
sys.modules["daycare_llm"] = fake
s = g.status(None, fresh=True)
assert s["mode"] == "shadow" and s["grok"] == grok and s["fallbacks24h"] == 2, s
assert s["fallback"] == "claude", s
assert s["ghl"] is None, "no GHL client -> null"
assert KEY_A not in json.dumps(s) and KEY_B not in json.dumps(s)
assert g.status() is s, "second call inside 30 s is served from cache"
# per-bot roster for the dashboard card: six bots, tools only ever on Owner Desk, last use from daycare_llm.last()
fake.last = lambda: {"parents": {"t": 1000.0, "ok": True, "err": ""}, "owner": {"t": 2000.0, "ok": False, "err": "TimeoutError: slow"}}
os.environ["FORGE_GROK_CONNECTORS"] = "Slack, Stripe"
s = g.status(None, fresh=True)
by = {b["id"]: b for b in s["bots"]}
assert list(by) == ["parents", "payments", "revive", "brief", "ads", "owner"], list(by)
assert by["owner"]["tools"] == ["Slack", "Stripe"] and all(by[k]["tools"] == [] for k in by if k != "owner"), by
assert by["parents"]["lastOk"] is True and by["owner"]["lastOk"] is False and by["payments"]["lastAt"] is None
assert by["owner"]["lastErr"].startswith("TimeoutError")
assert by["owner"]["toolsPolicy"] == "shared account, prompt allows reads on a clean first round"
assert all(by[k]["toolsPolicy"] == "shared account, prompt forbids use" for k in by if k != "owner")
del os.environ["FORGE_GROK_CONNECTORS"]
owner = {b["id"]: b for b in g.status(None, fresh=True)["bots"]}["owner"]
assert owner["tools"] == [] and owner["toolsPolicy"] == "shared account, prompt forbids use"
print("ok   passes daycare_llm health through; cached 30 s; no secrets; six-bot roster shows connector prompt policy")

# 5. alert hook: installs, posts once, dedupes within the hour, never raises
fresh()
sent = []
telegram_io.send_biz = lambda biz, text, **k: sent.append((biz, text))
assert g.install_alert_hook() is True and fake.on_fallback is g._on_fallback
fake.on_fallback("session expired")
fake.on_fallback({"reason": "other"})
assert len(sent) == 1 and sent[0][0] == "daycare", sent
assert sent[0][1] == "Grok bot down, Claude took over: session expired. Needs you: log Grok back in.", sent
g._ALERT["at"] -= g.ALERT_EVERY + 1
fake.on_fallback({"reason": "GrokHostUnreachable: grok host unreachable"})
assert sent[1:] == [("daycare", "Grok host down. Claude took over. Check the Grok browser host.")], sent

fresh()
fake.mode = lambda: "grok"
fake.fallback_on = lambda: False
with mock.patch.object(g, "_claude", return_value=True) as claude:
    s = g.status(fresh=True)
    assert s["fallback"] == "none" and s["claude"] is None, s
    claude.assert_not_called()
assert fake.on_fallback("NoFallback: GrokLoggedOut: login wall") is True
assert fake.on_fallback("NoFallback: TimeoutError: slow") is False
assert sent[2:] == [("daycare",
    "Grok down, no Claude backup. Replies are paused. Needs you: log Grok back in or check the Grok host.")], sent
g._ALERT["at"] -= g.ALERT_EVERY + 1
assert fake.on_fallback("NoFallback: GrokHostUnreachable: grok host unreachable") is True
assert sent[3:] == [("daycare", "Grok host down. Replies are paused. Check the Grok browser host.")], sent
print("ok   no-fallback status skips Claude; login and host outages still dedupe")

telegram_io.send_biz = boom
g._ALERT["at"] = 0.0
assert g._on_fallback("x") is False          # send failure swallowed
sys.modules["daycare_llm"] = None
assert g.install_alert_hook() is False       # no-op when daycare_llm is missing
print("ok   alert hook posts once per hour to the daycare chat, swallows errors, no-op without daycare_llm")

sys.modules.pop("daycare_llm", None)
import daycare_llm as dl

now = time.time()
asks = {"payments": {"t": now - 60, "ok": False, "err": "TimeoutError"},
        "revive": {"t": now - 3601, "ok": False, "err": "TimeoutError"}}
with mock.patch.dict(os.environ, {"FORGE_DAYCARE_LLM": "grok", "FORGE_DAYCARE_FALLBACK": "none",
                                  "FORGE_GROK_BOTS": "parents,owner"}), \
        mock.patch.object(dl, "last", return_value=asks), mock.patch.dict(dl._PROBES, clear=True), \
        mock.patch.object(dl, "_key", return_value=None), \
        mock.patch.object(dl, "_probe", return_value=(True, "ok")) as probe:
    s = g.status(fresh=True)
    assert s["grok"]["ok"] is False and "payments: last ask failed" in s["grok"]["detail"], s
    assert "revive" not in s["grok"]["detail"] and "brief" not in s["grok"]["detail"]
    by = {b["id"]: b for b in s["bots"]}
    assert by["payments"]["probe"] is None and by["payments"]["lastOk"] is False
    assert by["revive"]["lastOk"] is False and by["brief"]["lastOk"] is None
    assert probe.call_args_list == [mock.call("parents"), mock.call("owner")]
print("ok   status reports recent ask failures without probing extra bots")

print("OK — grokbot status")
