"""Grokbot status: one read-only, cached (30 s) answer to "is the daycare bot stack healthy?".

GET /api/grokbot/status -> status(). Every probe is wrapped, so it never raises, and it never
returns a secret: only booleans, short detail strings and an ISO timestamp. Probes are read-only
(Stripe GET /balance, one GHL contacts read, in-memory/on-disk presence checks). daycare_llm is
imported lazily, so this works before and after that module lands.

install_alert_hook() makes a Grok outage post at most one line an hour to the daycare chat.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

_TTL = 30.0
_LOCK = threading.Lock()
_CACHE: dict = {"at": 0.0, "val": None}
_ALERT: dict = {"at": 0.0}
ALERT_EVERY = 3600.0
_NO_LLM = "daycare_llm not installed"


def _try(fn, default=None):
    try:
        return fn()
    except Exception:  # noqa: BLE001 — a probe must never take the endpoint down
        return default


def _llm():
    try:
        import daycare_llm
        return daycare_llm
    except Exception:  # noqa: BLE001
        return None


def _health() -> dict:
    m = _llm()
    return (_try(lambda: m.health(), None) or {}) if m else {}


def _stripe() -> dict:
    """ATOB and AMT are probed separately. If both resolve to the same key (the current
    key_for_location behaviour), one balance read covers both and detail says so."""
    out = {"atob": None, "amt": None, "detail": "not checked"}
    try:
        import daycare_fees
        import stripe_io
        keys, res = {}, {}
        for name, loc in (("atob", daycare_fees.ATOB), ("amt", daycare_fees.AMT)):
            try:
                keys[name] = stripe_io.key_for_location(loc)
            except stripe_io.StripeError as e:
                res[name] = (False, e.message)
        shared = "atob" in keys and "amt" in keys and keys["atob"] == keys["amt"]
        done: dict = {}
        for name, key in keys.items():
            if key in done:
                res[name] = done[key]
                continue
            try:
                stripe_io._req("GET", "/balance", key=key)
                done[key] = res[name] = (True, "ok")
            except stripe_io.StripeError as e:
                done[key] = res[name] = (False, e.message)
        for name in ("atob", "amt"):
            out[name] = res[name][0] if name in res else None
        bad = [f"{n.upper()}: {res[n][1]}" for n in ("atob", "amt") if n in res and not res[n][0]]
        out["detail"] = "; ".join(bad) or "ok"
        if shared:
            out["detail"] += " | AMT shares the ATOB Stripe key (no separate AMT key); never send AMT pay links"
    except Exception as e:  # noqa: BLE001
        out["detail"] = "stripe probe failed: " + type(e).__name__
    return out


def _ghl(client):
    if client is None:
        return None
    import daycare_ghl
    h = daycare_ghl.health(client)
    return bool(h.get("connected"))


def _supabase():
    import daycare_supabase
    return bool(daycare_supabase.load_config().configured)   # config present; no live ping exists


def _slack():
    import os
    if os.environ.get("FORGE_SLACK", "0") == "0":
        return None
    import slack_io
    return bool(slack_io.status().get("connected"))


def _brain():
    import brain_io
    return bool(brain_io.available())


def _claude():
    import forge_heartbeat
    return bool(forge_heartbeat.ai_health().get("ok"))


# Connector access is shared by the grok.com account. The box reports its prompt policy.
ROSTER = (("parents", "ATOB Parents", "drafts parent replies"), ("payments", "ATOB Payments", "drafts money-topic replies"),
          ("revive", "ATOB Revive", "drafts cold-lead check-ins"), ("brief", "ATOB Brief", "writes the growth brief"),
          ("ads", "ATOB Ads", "judges and proposes ads"), ("owner", "ATOB Owner Desk", "your chat: reads, tags, drafts"))


def _bots(m, grok_bots):
    import os
    last = _try(lambda: m.last(), {}) if m else {}
    # asks from before the last restart fill the display fields only; grok.ok never reads them
    last = {**(_try(lambda: m.last_persisted(), {}) if m else {}), **last}
    out = []
    for key, name, job in ROSTER:
        l = last.get(key) or {}
        if key == "owner":
            raw = os.environ.get("FORGE_GROK_CONNECTORS", "").strip()
            tools = [c.strip() for c in raw.split(",") if c.strip()]
        else:
            tools = []
        policy = "shared account, prompt allows reads on a clean first round" if tools else "shared account, prompt forbids use"
        out.append({"id": key, "name": name, "job": job, "tools": tools, "toolsPolicy": policy,
                    "probe": (grok_bots or {}).get(key), "lastAt": l.get("t"), "lastOk": l.get("ok"), "lastErr": l.get("err") or "",
                    "persisted": bool(l.get("persisted")), "ageSec": max(0, int(time.time() - l["t"])) if l.get("t") else None})
    return out


def _last_action():
    try:
        import grok_actions
        return grok_actions.last_action()
    except Exception:  # noqa: BLE001
        return None


def status(ghl_client=None, fresh: bool = False) -> dict:
    """Aggregated status. `ghl_client` = the daycare GHLClient (the route passes it); None -> ghl null."""
    now = time.time()
    with _LOCK:
        if not fresh and _CACHE["val"] and now - _CACHE["at"] < _TTL:
            return _CACHE["val"]
    h = _health()
    m = _llm()
    fallback = h.get("fallback", "claude")
    grok = h.get("grok") or {"ok": False, "detail": _NO_LLM}
    out = {
        "mode": _try(lambda: str(m.mode()), "unknown") if m else "not installed",
        "grok": grok,
        "stripe": _try(_stripe, {"atob": None, "amt": None, "detail": "probe failed"}),
        "ghl": _try(lambda: _ghl(ghl_client)),
        "supabase": _try(_supabase),
        "slack": _try(_slack),
        "brain": _try(_brain),
        "claude": None if fallback == "none" else _try(_claude),
        "fallback": fallback,
        "fallbacks24h": h.get("fallbacks_24h"),
        "bots": _try(lambda: _bots(m, grok.get("bots")), []),
        "lastAction": _last_action(),
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    with _LOCK:
        _CACHE.update(at=now, val=out)
    return out


def _on_fallback(reason="", *_a, **_k):
    """Fallback hook: one deduped (1/hour) daycare-chat line. Never raises."""
    try:
        now = time.time()
        with _LOCK:
            if now - _ALERT["at"] < ALERT_EVERY:
                return False
            _ALERT["at"] = now
        if isinstance(reason, dict):   # hook arg shape is not pinned: accept a string or an event dict
            reason = reason.get("reason") or reason.get("detail") or reason.get("error")
        text = " ".join(str(reason or "unknown").split())[:160]
        host_down = text.removeprefix("NoFallback: ").startswith("GrokHostUnreachable:")
        if not _try(lambda: _llm().fallback_on(), True):
            message = ("Grok host down. Replies are paused. Check the Grok browser host." if host_down else
                       "Grok down, no Claude backup. Replies are paused. Needs you: log Grok back in or check the Grok host.")
        elif host_down:
            message = "Grok host down. Claude took over. Check the Grok browser host."
        else:
            message = f"Grok bot down, Claude took over: {text}. Needs you: log Grok back in."
        import telegram_io
        telegram_io.send_biz("daycare", message)
        return True
    except Exception:  # noqa: BLE001
        return False


def install_alert_hook() -> bool:
    """Point daycare_llm.on_fallback at the deduped alert. False (no-op) if daycare_llm is missing."""
    m = _llm()
    if m is None:
        return False
    try:
        m.on_fallback = _on_fallback
        return True
    except Exception:  # noqa: BLE001
        return False
