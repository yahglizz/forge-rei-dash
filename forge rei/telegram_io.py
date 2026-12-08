"""telegram_io.py — Telegram alerts + tap-to-approve for FORGE REI OS.

Pushes operator alerts to Telegram (hot lead, warm+ reply-ready for review, weekly
missed sweep, Scout->Marcus handoffs, agency/Dyson+Eco activity) and lets the operator
tap inline buttons to Approve & send / Dismiss / Hand to Marcus — straight from their
phone, no public port. Outbound = sendMessage; inbound = getUpdates long-poll (box-only).

Design (mirrors retell_io.py / review_agent._claude / scout_triage._load_env_file):
  • stdlib only (json, os, time, threading, urllib).
  • Secrets live OUTSIDE the web root: forge-telegram/config/telegram.env, folded into the
    env at import (os.environ.setdefault — real env wins). The token is NEVER served.
  • State (per-event toggles, quiet hours, getUpdates offset, dedupe ring) persists to
    marcus_state/telegram.json behind a threading.Lock.
  • Best-effort everywhere: on_bus_message / send / run_forever NEVER raise; failures are
    swallowed and stored in lastError so the dashboard stays up.

Graceful when no token: configured()->False, settings() still works, send() returns an
error dict, run_forever() returns immediately (no busy spin).
"""
import json
import os
import re
import threading
import difflib
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import forge_heartbeat

HERE = Path(__file__).resolve().parent
TG_DIR = HERE.parent / "forge-telegram"                 # config + .env (outside web root)
STATE = HERE / "marcus_state" / "telegram.json"         # toggles + offset + dedupe
API_BASE = "https://api.telegram.org"

_LOCK = threading.Lock()

# How long a dedupe_key blocks a repeat send (seconds).
_DEDUPE_WINDOW = 15 * 60
# Max dedupe entries kept (ring trim).
_DEDUPE_MAX = 200

# Default per-event toggles + quiet hours — written into STATE on first save/read.
_DEFAULT_TOGGLES = {
    "hot_lead": True,
    "proposal": True,
    "missed_sweep": True,
    "handoff": True,
    "agency": True,
    "edit_request": True,   # new client edit request (agency portal + admin)
    "dyson_plan": True,     # Dyson drafted a plan → approve & ship
}
_DEFAULT_QUIET = {"enabled": False, "start": 22, "end": 7}  # local hour ints

# Callbacks the connector registers (set_actions). action -> callable(arg) -> dict.
_ACTIONS = {}


# ── env load (import-time) ────────────────────────────────────────────────────
def _load_env_file(p):
    """Fold forge-telegram/config/telegram.env into the environment (real env wins)."""
    try:
        if p.exists():
            for line in p.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())
    except Exception:
        pass


# Telegram keys come from master.env only (agent_env, shared names); telegram.env is not read.
import agent_env  # noqa: E402
for _k, _v in agent_env.load_agent_env("SHARED").items():
    os.environ.setdefault(_k, _v)


# ── config resolvers ──────────────────────────────────────────────────────────
def _token():
    return (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()


def _chat_id():
    return (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()


def _allowed_ids():
    """User ids explicitly allowed to trigger callbacks (TELEGRAM_ALLOWED_IDS comma list)."""
    raw = (os.environ.get("TELEGRAM_ALLOWED_IDS") or "").strip()
    return [x.strip() for x in raw.split(",") if x.strip()]


def _authorized(from_id, chat_id):
    """Authorize a button tap. Two-factor: the message must be in the CONFIGURED chat AND
    the tapper must be allowed. This closes the group hole — in a team group the shared
    chat id is NOT enough; each member's user id must be listed in TELEGRAM_ALLOWED_IDS.

    - Private DM (no allowlist set): allowed only when chat_id == from_id == TELEGRAM_CHAT_ID
      (the operator messaging their own bot).
    - Otherwise: chat_id must equal TELEGRAM_CHAT_ID AND from_id must be in the allowlist.
    Default-deny on anything missing/mismatched.
    """
    from_id, chat_id = str(from_id or ""), str(chat_id or "")
    cid = _chat_id()
    if not cid or not from_id or not chat_id:
        return False
    biz_chat = chat_id in _biz_chats().values()
    if chat_id != cid and not biz_chat:     # tap must come from HQ or a bound business chat
        return False
    allowed = _allowed_ids()
    if allowed:
        return from_id in allowed           # explicit allowlist (required for team groups)
    if biz_chat:
        # A business group the operator bound: only the operator (HQ is their DM, so the
        # HQ chat id IS their user id) may tap. Anyone else in the group is refused.
        return not cid.startswith("-") and from_id == cid
    return chat_id == from_id == cid        # personal DM fallback (operator's own chat)


# ── per-business chats ────────────────────────────────────────────────────────
# Each business gets its own Telegram group: create it, add the alerts bot, type
# `/bind daycare` (or agency / wholesale) there. Env TELEGRAM_CHAT_<BIZ> overrides a
# binding. An unbound business falls back to the main chat (HQ), so nothing is lost.
# HQ keeps system alerts (watchdog, AI health, sync), the daily brief/recap and Orion.
BUSINESSES = ("wholesale", "agency", "daycare", "dropship")
_BIZ_LABEL = {"wholesale": "🏠 Wholesale", "agency": "📣 Agency", "daycare": "🏫 Daycare",
              "dropship": "🛒 Dropship"}
_BIZ_AGENT = {"wholesale": "marcus", "agency": "dyson", "daycare": "solomon", "dropship": "midas"}


def _biz_chats():
    """business -> chat id for every bound business (env wins over a /bind)."""
    with _LOCK:
        bound = _load().get("bizChats") or {}
    out = {b: str((v or {}).get("id") or "") for b, v in bound.items() if b in BUSINESSES}
    for b in BUSINESSES:
        env = (os.environ.get(f"TELEGRAM_CHAT_{b.upper()}") or "").strip()
        if env:
            out[b] = env
    return {b: c for b, c in out.items() if c}


def chat_for(business=None):
    """Where an alert for `business` goes: its own chat if bound, else HQ (main chat)."""
    return _biz_chats().get(str(business or "").lower()) or _chat_id()


def _business_of_chat(chat_id):
    return next((b for b, c in _biz_chats().items() if c == str(chat_id)), None)


def configured():
    """True only when both a bot token and a chat id are present."""
    return bool(_token()) and bool(_chat_id())


# ── state persistence (threading.Lock, _load/_save) ───────────────────────────
def _load():
    """Load STATE, filling sane defaults. Always returns a usable dict."""
    base = {
        "toggles": dict(_DEFAULT_TOGGLES),
        "quietHours": dict(_DEFAULT_QUIET),
        "offset": 0,            # last consumed getUpdates update_id (alerts bot)
        "agentOffset": 0,       # last consumed update_id for the dedicated agent bot
        "dedupe": {},           # dedupe_key -> epoch seconds last sent
        "lastError": None,
        "lastSentAt": None,
        "bizChats": {},         # business -> {"id", "title", "boundAt"} (set by /bind)
    }
    try:
        if STATE.exists():
            data = json.loads(STATE.read_text())
            if isinstance(data, dict):
                # merge toggles/quietHours so new keys get defaults
                tg = dict(_DEFAULT_TOGGLES)
                tg.update(data.get("toggles") or {})
                base["toggles"] = tg
                qh = dict(_DEFAULT_QUIET)
                qh.update(data.get("quietHours") or {})
                base["quietHours"] = qh
                if isinstance(data.get("offset"), int):
                    base["offset"] = data["offset"]
                if isinstance(data.get("agentOffset"), int):
                    base["agentOffset"] = data["agentOffset"]
                if isinstance(data.get("dedupe"), dict):
                    base["dedupe"] = data["dedupe"]
                base["lastError"] = data.get("lastError")
                base["lastSentAt"] = data.get("lastSentAt")
                if isinstance(data.get("bizChats"), dict):
                    base["bizChats"] = data["bizChats"]
    except Exception:
        pass
    return base


def _save(state):
    """Persist STATE atomically (tmp + os.replace) so a crash can't corrupt it or strand a
    stale getUpdates offset (which would replay callbacks). Never raises."""
    try:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state))
        os.replace(tmp, STATE)
    except Exception:
        pass


_SLACK_TOKEN_RE = re.compile(r"x(?:ox[abposr]|app)-[A-Za-z0-9-]+")


def _redact(s):
    """Strip the bot token from any string before it's stored/returned (errors can contain
    the /bot<TOKEN>/ URL). Slack tokens (xoxb-/xoxp-/xapp-…) are masked too."""
    s = "" if s is None else str(s)
    for tok in (_token(), _agent_token()):
        if tok and tok in s:
            s = s.replace(tok, "***")
    return _SLACK_TOKEN_RE.sub("***", s)


def _set_error(err):
    """Record a TOKEN-REDACTED lastError without clobbering other state (best-effort)."""
    with _LOCK:
        st = _load()
        st["lastError"] = _redact(err) if err is not None else None
        _save(st)


# ── escaping (HTML parse_mode) ────────────────────────────────────────────────
def _esc(s):
    """Minimal HTML escape so a stray <, >, or & from a seller name/text can't break parse."""
    if s is None:
        return ""
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


# ── Telegram API helper ───────────────────────────────────────────────────────
def _agent_token():
    """Optional SECOND bot dedicated to agent chat (TELEGRAM_AGENT_BOT_TOKEN). When set,
    its own poll loop routes every DM straight to the agents — a clean separate inbox."""
    return (os.environ.get("TELEGRAM_AGENT_BOT_TOKEN") or "").strip()


def _api(method, payload, timeout=15, token=None):
    """POST to the Bot API. Returns the parsed JSON dict. Raises on transport/HTTP error
    (callers catch). `token` overrides the default alerts-bot token (used by the agent bot)."""
    token = token or _token()
    if not token:
        raise RuntimeError("telegram not configured")
    url = f"{API_BASE}/bot{token}/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"content-type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8")
    return json.loads(raw) if raw.strip() else {}


# ── public: settings ──────────────────────────────────────────────────────────
def settings():
    """Operator-visible settings. NEVER includes the raw token (only booleans)."""
    with _LOCK:
        st = _load()
    return {
        "configured": configured(),
        "chatSet": bool(_chat_id()),
        "tokenSet": bool(_token()),
        "toggles": st["toggles"],
        "quietHours": st["quietHours"],
        "lastError": st.get("lastError"),
        "lastSentAt": st.get("lastSentAt"),
        "agentBotSet": bool(_agent_token()),
        "bizChats": {b: b in _biz_chats() for b in BUSINESSES},
        "agentLoop": dict(_AGENT_LOOP),
    }


def save_settings(body):
    """Merge body.toggles / body.quietHours into STATE; return settings(). Best-effort."""
    body = body if isinstance(body, dict) else {}
    with _LOCK:
        st = _load()
        incoming_toggles = body.get("toggles")
        if isinstance(incoming_toggles, dict):
            for k, v in incoming_toggles.items():
                if k in _DEFAULT_TOGGLES:
                    st["toggles"][k] = bool(v)
        incoming_quiet = body.get("quietHours")
        if isinstance(incoming_quiet, dict):
            qh = st["quietHours"]
            if "enabled" in incoming_quiet:
                qh["enabled"] = bool(incoming_quiet["enabled"])
            for hk in ("start", "end"):
                if hk in incoming_quiet:
                    try:
                        qh[hk] = max(0, min(23, int(incoming_quiet[hk])))
                    except Exception:
                        pass
        _save(st)
    return settings()


# ── public: send ──────────────────────────────────────────────────────────────
def _dedupe_seen(dedupe_key):
    """Read-only: True if dedupe_key was sent within the window. Trims expired entries."""
    if not dedupe_key:
        return False
    now = time.time()
    with _LOCK:
        st = _load()
        ring = {k: v for k, v in (st.get("dedupe") or {}).items()
                if isinstance(v, (int, float)) and (now - v) < _DEDUPE_WINDOW}
        st["dedupe"] = ring
        _save(st)
        return dedupe_key in ring


def _dedupe_commit(dedupe_key):
    """Mark dedupe_key as sent NOW (called only after a successful delivery)."""
    if not dedupe_key:
        return
    now = time.time()
    with _LOCK:
        st = _load()
        ring = {k: v for k, v in (st.get("dedupe") or {}).items()
                if isinstance(v, (int, float)) and (now - v) < _DEDUPE_WINDOW}
        ring[dedupe_key] = now
        if len(ring) > _DEDUPE_MAX:
            ring = dict(sorted(ring.items(), key=lambda kv: kv[1], reverse=True)[:_DEDUPE_MAX])
        st["dedupe"] = ring
        _save(st)


# ── Slack mirror (FORGE_CHAT_TRANSPORT = telegram (default) | both | slack) ────
# telegram: nothing below runs past the mode check. both: every delivered Telegram message is
# copied to Slack on a daemon thread (never delays or breaks the Telegram send). slack: send /
# send_photo / _send_to skip Telegram and return slack_io's result in Telegram's {ok}/{error}
# shape. origin_chat = the Telegram chat a card (and its pgo token) was issued for, so a Slack
# tap can confirm it (slack_io.handle_interaction).
def _slack_mode():
    try:
        import slack_io
        return slack_io.mode()
    except Exception:  # noqa: BLE001 — a broken slack_io must never touch Telegram
        return "telegram"


def _slack_send(kind, kw):
    """One slack_io delivery. kind: send | send_photo | send_to. -> bool. Never raises."""
    try:
        import slack_io
        kw = dict(kw)
        if kind == "send_to":                 # raw chat id -> that chat's business (HQ otherwise)
            chat = str(kw.pop("chat_id"))
            kw["business"] = _business_of_chat(chat)
            kw.setdefault("origin_chat", chat)
            kind = "send"
        if kind == "send_photo":
            return bool(slack_io.send_photo(kw.pop("image_url"), kw.pop("caption"), **kw))
        return bool(slack_io.send(kw.pop("text"), **kw))
    except Exception as e:  # noqa: BLE001 — type only: the error text could carry the body
        print(f"[slack] mirror {kind} failed: {type(e).__name__}", flush=True)
        return False


def _mirror(kind, **kw):
    """Copy a delivered Telegram message to Slack (fire-and-forget). No-op in telegram mode."""
    try:
        if _slack_mode() != "telegram":
            threading.Thread(target=_slack_send, args=(kind, kw), daemon=True,
                             name="slack-mirror").start()
    except Exception:  # noqa: BLE001
        pass


def _slack_only(kind, **kw):
    """FORGE_CHAT_TRANSPORT=slack: Slack is the only transport (synchronous, like Telegram).
    A failure is returned and recorded (lastError; slack_io logged the reason), never dropped."""
    if _slack_send(kind, kw):
        return {"ok": True, "slack": True}
    _set_error("slack send failed")
    return {"error": "slack send failed"}


def send(text, buttons=None, dedupe_key=None, business=None):
    """Send an HTML message to `business`'s own chat (HQ when none/unbound). Returns {ok}
    or {error}.

    buttons = list[list[{text, callback_data}]] -> inline_keyboard. Dedupe: if dedupe_key
    was sent in the last ~15 min, skip (returns {ok, skipped}). Never raises."""
    if _slack_mode() == "slack":
        return _slack_only("send", text=text, business=business, buttons=buttons,
                           dedupe_key=dedupe_key, origin_chat=chat_for(business) or None)
    if not configured():
        return {"error": "telegram not configured"}
    # dedupe is checked here but only COMMITTED after a successful send, so a transient
    # failure doesn't suppress the retry for the whole window.
    if _dedupe_seen(dedupe_key):
        return {"ok": True, "skipped": "dedupe"}
    payload = {
        "chat_id": chat_for(business),
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    try:
        resp = _api("sendMessage", payload, timeout=10)
        if not isinstance(resp, dict) or not resp.get("ok", False):
            err = (resp.get("description") if isinstance(resp, dict) else None) or "sendMessage failed"
            _set_error(err)
            return {"error": _redact(err)}
        _dedupe_commit(dedupe_key)
        with _LOCK:
            st = _load()
            st["lastSentAt"] = int(time.time())
            st["lastError"] = None
            _save(st)
        result = resp.get("result") or {}
        _mirror("send", text=text, business=business, buttons=buttons, dedupe_key=dedupe_key,
                origin_chat=payload["chat_id"], tg_message_id=result.get("message_id"),
                tg_chat_id=payload["chat_id"])
        return {"ok": True, "messageId": result.get("message_id")}
    except Exception as e:  # noqa: BLE001
        _set_error(e)
        return {"error": _redact(e)}


def send_biz(business, text, buttons=None, dedupe_key=None):
    """send() to one business's own chat — the call-site form: send_biz("daycare", text)."""
    return send(text, buttons=buttons, dedupe_key=dedupe_key, business=business)


CAPTION_MAX = 1024        # Telegram's sendPhoto caption limit


def send_photo(business, image_url, caption, buttons=None, dedupe_key=None):
    """sendPhoto by URL to `business`'s chat (HQ when unbound) — same routing + dedupe as
    send_biz. Caption is cut to 1024 chars. If Telegram refuses the photo (bad/expired URL,
    unsupported type) it falls back to a text message carrying the link, buttons kept.
    Returns {ok, messageId, photo:bool} or {error}. Never raises."""
    if _slack_mode() == "slack":
        return _slack_only("send_photo", image_url=image_url, caption=caption, business=business,
                           buttons=buttons, dedupe_key=dedupe_key,
                           origin_chat=chat_for(business) or None)
    if not configured():
        return {"error": "telegram not configured"}
    if _dedupe_seen(dedupe_key):
        return {"ok": True, "skipped": "dedupe"}
    caption = str(caption or "")
    cap = caption if len(caption) <= CAPTION_MAX else caption[:CAPTION_MAX - 1] + "…"
    payload = {"chat_id": chat_for(business), "photo": str(image_url or ""), "caption": cap,
               "parse_mode": "HTML"}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    try:
        resp = _api("sendPhoto", payload, timeout=20)
        if isinstance(resp, dict) and resp.get("ok"):
            _dedupe_commit(dedupe_key)
            with _LOCK:
                st = _load()
                st["lastSentAt"] = int(time.time())
                st["lastError"] = None
                _save(st)
            mid = (resp.get("result") or {}).get("message_id")
            # success only: the failure path below falls back to send(), which mirrors itself
            _mirror("send_photo", image_url=image_url, caption=caption, business=business,
                    buttons=buttons, dedupe_key=dedupe_key, origin_chat=payload["chat_id"],
                    tg_message_id=mid, tg_chat_id=payload["chat_id"])
            return {"ok": True, "photo": True, "messageId": mid}
        err = (resp.get("description") if isinstance(resp, dict) else None) or "sendPhoto failed"
    except Exception as e:  # noqa: BLE001
        err = str(e)
    _set_error(f"sendPhoto: {err}")
    out = send(f"{caption}\n\n🖼 <a href=\"{_esc(image_url)}\">Image</a>", buttons=buttons,
               dedupe_key=dedupe_key, business=business)
    return {**out, "photo": False, "photoError": _redact(err)[:200]} if isinstance(out, dict) else out


def send_test():
    """Operator 'Send test' button -> a friendly confirmation message."""
    return send("✅ FORGE REI OS connected to Telegram. Alerts are live.")


# ── public: callback action registry ──────────────────────────────────────────
def set_actions(d):
    """Stash callables for callback dispatch. Keys: approve(pid), mdismiss(pid),
    handoff(conv_id), scoutdismiss(conv_id). Each returns a dict {ok|error}."""
    global _ACTIONS
    if isinstance(d, dict):
        _ACTIONS = dict(d)


# ── event classification + button building ────────────────────────────────────
def _event_class(msg):
    """Map a bus message to an event class, or None to skip."""
    data = msg.get("data") if isinstance(msg.get("data"), dict) else {}
    dtype = data.get("type")
    if dtype == "collab":   # agent ⇄ agent consult traffic: internal, already shown in the chat — never a ping
        return None
    if dtype in ("hot_lead", "proposal", "missed_sweep", "skill_proposal",
                 "edit_request", "dyson_plan"):
        return dtype
    if msg.get("kind") == "handoff":
        # Solomon's brief delegations are daycare content (may name families); the "handoff" class
        # pings the WHOLESALE chat, so keep them on the bus only. Scout/Atlas/Ace -> Marcus still ping.
        return None if msg.get("from") == "solomon" else "handoff"
    if msg.get("from") in ("dyson", "eco"):
        return "agency"
    return None


_CLASS_BUSINESS = {"hot_lead": "wholesale", "proposal": "wholesale", "missed_sweep": "wholesale",
                   "handoff": "wholesale", "edit_request": "agency", "dyson_plan": "agency",
                   "agency": "agency"}      # skill_proposal (cross-business) stays in HQ


# Marcus classification -> tier. Only hot/warm get a proposal notification.
_TIER = {
    "READY": "hot", "PRICE": "hot",
    "HELP": "warm", "CONTINUE": "warm",
    "NRN": "nurture", "DNC": "dead",
}


def _proposal_is_warm_or_better(data):
    """Warm-or-better filter for proposals: notify only if tier in {hot,warm}."""
    cls = (data.get("cls") or "").upper()
    tier = _TIER.get(cls)
    # Unknown classification -> default to allowing (don't silently drop a real reply).
    if tier is None:
        return True
    return tier in ("hot", "warm")


def _in_quiet_hours(quiet):
    """True if quiet hours are enabled and the current local hour is inside the window."""
    if not (quiet and quiet.get("enabled")):
        return False
    try:
        start = int(quiet.get("start", 22))
        end = int(quiet.get("end", 7))
    except Exception:
        return False
    hour = time.localtime().tm_hour
    if start == end:
        return False
    if start < end:
        return start <= hour < end
    # window wraps past midnight (e.g. 22 -> 7)
    return hour >= start or hour < end


def _buttons_for(cls, data):
    """Inline keyboard per event class. None = no buttons."""
    pid = data.get("pid")
    conv = data.get("convId")
    if cls == "proposal" and pid:
        return [
            [{"text": "✅ Approve & send", "callback_data": f"approve:{pid}"}],
            [{"text": "\U0001f5d1 Dismiss", "callback_data": f"mdismiss:{pid}"}],
        ]
    if cls == "hot_lead" and conv:
        # 2026-12-08 owner: Grok bots own wholesale handoffs now, so no "Hand to Marcus"
        # button. The handoff: callback handler stays for cards already sent.
        return [
            [{"text": "\U0001f515 Dismiss", "callback_data": f"scoutdismiss:{conv}"}],
        ]
    if cls == "skill_proposal" and pid:
        return [
            [{"text": "✅ Adopt skill", "callback_data": f"skillgo:{pid}"}],
            [{"text": "\U0001f5d1 Dismiss", "callback_data": f"skillno:{pid}"}],
        ]
    if cls == "edit_request":
        rid = data.get("requestId")
        if rid:
            return [
                [{"text": "\U0001f6e0 Plan with Dyson", "callback_data": f"dysonplan:{rid}"}],
                [{"text": "\U0001f5d1 Dismiss", "callback_data": f"reqdismiss:{rid}"}],
            ]
    if cls == "dyson_plan":
        did = data.get("draftId")
        if did:
            return [
                [{"text": "✅ Approve & ship", "callback_data": f"dysongo:{did}"}],
                [{"text": "\U0001f5d1 Reject", "callback_data": f"dysonno:{did}"}],
            ]
    return None


def _compose_agency_text(msg, data):
    """HTML message for agency edit-request events (new request / Dyson plan)."""
    dtype = data.get("type")
    parts = [_esc(msg.get("text") or "")]
    client = data.get("client")
    title = data.get("title")
    meta = []
    if client:
        meta.append(f"<b>{_esc(client)}</b>")
    if data.get("reqType"):
        meta.append(_esc(data.get("reqType")))
    if data.get("priority"):
        meta.append(_esc(str(data.get("priority")).title()))
    if data.get("risk"):
        meta.append(f"{_esc(str(data.get('risk')).title())} risk")
    if meta:
        parts.append(" · ".join(meta))
    if title:
        parts.append(f"📝 <b>{_esc(str(title)[:200])}</b>")
    if dtype == "edit_request" and data.get("detail"):
        parts.append(f"\"{_esc(str(data.get('detail'))[:400])}\"")
    if dtype == "dyson_plan":
        reco = data.get("recommendation")
        if reco:
            who = ("🤖 <b>Agent can handle this</b>" if reco == "agent"
                   else "👤 <b>Recommend you do this one</b>")
            rr = data.get("recommendationReason")
            parts.append(who + (f" — {_esc(str(rr)[:200])}" if rr else ""))
        n = data.get("filesCount") or 0
        if n:
            changed = data.get("changedFiles") or []
            flist = (": " + _esc(", ".join(changed[:4]))) if changed else ""
            parts.append(f"✍️ <b>{n} file(s) written</b>{flist} — tap Approve to open the PR.")
        if data.get("summary"):
            parts.append(_esc(str(data.get("summary"))[:300]))
        steps = data.get("steps") or []
        if steps:
            body = "\n".join(f"{i+1}. {_esc(str(s)[:120])}" for i, s in enumerate(steps[:6]))
            parts.append(f"<b>Plan:</b>\n{body}")
    return "\n\n".join(p for p in parts if p)


def _compose_text(msg, data):
    """Clean HTML message: headline + name/phone, the SELLER'S message that triggered this,
    and (for a reply proposal) Marcus's drafted reply so the operator can approve in context."""
    if data.get("type") in ("edit_request", "dyson_plan"):
        return _compose_agency_text(msg, data)
    parts = [_esc(msg.get("text") or "")]
    name = data.get("name")
    phone = data.get("phone")
    detail = []
    if name:
        detail.append(f"<b>{_esc(name)}</b>")
    if phone:
        detail.append(_esc(phone))
    if detail:
        parts.append(" · ".join(detail))
    # what the seller actually said (the trigger) — inbound (proposal) or lastMessage (hot lead)
    said = data.get("inbound") or data.get("lastMessage")
    if said:
        parts.append(f"💬 <b>Seller:</b> \"{_esc(str(said)[:400])}\"")
    # the draft you'd be approving (reply proposals only)
    reply = data.get("reply")
    if reply:
        parts.append(f"✍️ <b>Marcus's draft:</b> \"{_esc(str(reply)[:400])}\"")
    return "\n\n".join(p for p in parts if p)


# ── public: the bus tap ───────────────────────────────────────────────────────
def on_bus_message(msg):
    """Best-effort bus tap: filter -> build -> send. NEVER raises."""
    try:
        if not isinstance(msg, dict):
            return None
        if not configured():
            return None
        cls = _event_class(msg)
        if cls is None:
            return None

        data = msg.get("data") if isinstance(msg.get("data"), dict) else {}

        # per-event toggle + quiet hours (cheap, no network)
        with _LOCK:
            st = _load()
        toggles = st.get("toggles") or _DEFAULT_TOGGLES
        toggle_key = "proposal" if cls == "proposal" else cls  # hot_lead|missed_sweep|handoff|agency
        if not toggles.get(toggle_key, True):
            return None
        if _in_quiet_hours(st.get("quietHours")):
            return None
        if cls == "proposal" and not _proposal_is_warm_or_better(data):
            return None

        buttons = _buttons_for(cls, data)
        text = _compose_text(msg, data)
        dedupe_key = f"{cls}:" + str(
            data.get("pid") or data.get("convId") or data.get("requestId")
            or data.get("draftId") or msg.get("id"))
        # Fire the network send on a daemon thread so a slow Telegram POST can NEVER block
        # the caller — agent_bus.send is sometimes called while Marcus holds its engine lock.
        threading.Thread(target=send, args=(text, buttons),
                         kwargs={"dedupe_key": dedupe_key,
                                 "business": _CLASS_BUSINESS.get(cls)}, daemon=True).start()
        return {"ok": True, "queued": True}
    except Exception as e:  # noqa: BLE001
        try:
            _set_error(e)
        except Exception:
            pass
        return None


# ── callback dispatch ─────────────────────────────────────────────────────────
def _result_text(action, result):
    """Short human result for answerCallbackQuery + the editMessageText footer."""
    if isinstance(result, dict) and result.get("error"):
        return f"⚠ {result['error']}"
    # Dyson approve → ship: surface the real outcome + the PR link (not a static label).
    if action == "dysongo" and isinstance(result, dict):
        ap = result.get("apply") or {}
        if ap.get("ok"):
            url = ap.get("url") or ""
            return "✅ Shipped — PR opened" + (f": {url}" if url else " (Vercel deploys on merge)")
        if ap:  # approved but the ship couldn't complete (no repo linked / no token)
            return f"⚠ Approved, not shipped: {ap.get('detail', 'deploy failed')}"
    if isinstance(result, dict) and result.get("message"):
        return f"✅ {result['message']}"
    labels = {
        "approve": "✅ Approved & sent",
        "mdismiss": "\U0001f5d1 Dismissed",
        "handoff": "\U0001f91d Handed to Marcus",
        "scoutdismiss": "\U0001f515 Dismissed",
        "opspause": "🕐 Agents clocked out",
        "opsresume": "🟢 Agents clocked in",
        "dysonplan": "\U0001f6e0 Dyson is drafting a plan…",
        "reqdismiss": "\U0001f5d1 Request dismissed",
        "dysongo": "✅ Approved — shipping",
        "dysonno": "\U0001f5d1 Plan rejected",
        "quotesend": "💲 Quote sent",
    }
    return labels.get(action, "✅ Done")


# W2-6: which agent a tap acts for, by callback-action prefix (action log only).
_TAP_AGENT = (("approve", "marcus", "wholesale"), ("mdismiss", "marcus", "wholesale"),
              ("handoff", "scout", "wholesale"), ("scoutdismiss", "scout", "wholesale"),
              ("ace", "ace", "wholesale"), ("dyson", "dyson", "agency"),
              ("reqdismiss", "dyson", "agency"), ("skill", "skill_forge", None),
              ("ops", "operator", None), ("pgo", "partner", None), ("pno", "partner", None),
              ("ads", "solomon", "daycare"), ("startsend", "solomon", "daycare"),
              ("quotesend", "solomon", "daycare"))   # daycare_ads_tg cards (2026-10-17)


def _foreign_mac_tap(tok, from_id):
    """A Mac card runs a shell as the owner, so an allowlisted teammate's tap doesn't count. No owner
    ids set = nobody's does."""
    import agent_gateway
    import telegram_agent
    return telegram_agent.is_mac_card(tok) and not agent_gateway.is_owner(from_id)


def _slack_claim(chat_id, message_id):
    """slack_io.claim_for_telegram, called when the Slack transport is on or its card registry
    exists (a rollback to telegram mode). It raising (it should not) = "unreadable": the card
    may have been used in Slack, so refuse (fail closed) but keep the buttons."""
    try:
        import slack_io
        return slack_io.claim_for_telegram(chat_id, message_id)
    except Exception:  # noqa: BLE001
        return "unreadable"


def _handle_callback(cq, token=None, agent_chat=False):
    """Authorize, dispatch to a registered action, then ack + edit the message.

    The dedicated agent bot sends its own inline buttons. Telegram delivers taps
    for those buttons to that same bot token, so ack/edit must use `token` too.
    """
    cq_id = cq.get("id")
    from_id = str((cq.get("from") or {}).get("id", ""))
    message = cq.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = str(chat.get("id", ""))
    message_id = message.get("message_id")

    # AUTHORIZATION (mandatory security control): two-factor — right chat AND allowed user.
    # A shared group chat id alone is NOT enough (see _authorized). Otherwise refuse.
    authorized = _msg_authorized(from_id) if agent_chat else _authorized(from_id, chat_id)
    if not authorized:
        # Say WHY. With TELEGRAM_ALLOWED_IDS empty the DM fallback needs
        # chat_id == from_id == TELEGRAM_CHAT_ID, which can never hold in a group — so
        # the day this chat becomes a group every button dies. Without this line that
        # failure is completely silent. Ids only; no token, no message text.
        print(f"[telegram] tap REFUSED from_id={from_id or '?'} chat_id={chat_id or '?'} "
              f"configured_chat={_chat_id() or '(unset)'} "
              f"allowlist={'set' if _allowed_ids() else 'EMPTY — DM-only fallback'}",
              flush=True)
        try:
            _api("answerCallbackQuery",
                 {"callback_query_id": cq_id, "text": "Not authorized", "show_alert": True},
                 timeout=10, token=token)
        except Exception:  # noqa: BLE001
            pass
        return

    raw = cq.get("data") or ""
    action, _, arg = raw.partition(":")
    if action == "pgo" and _foreign_mac_tap(arg, from_id):     # the card and its buttons stay for the owner
        try:
            _api("answerCallbackQuery", {"callback_query_id": cq_id, "show_alert": True,
                                         "text": "Only the owner can run a Mac command"}, timeout=10, token=token)
        except Exception:  # noqa: BLE001
            pass
        return
    # C4 claim: whenever Slack's card registry exists (M1: also after a rollback to telegram
    # mode) or the transport is on. No registry + transport off = exactly today's flow.
    claim = ("free" if message_id is None
             or not (os.path.exists(STATE.parent / "slack_cards.json") or _slack_mode() != "telegram")
             else _slack_claim(chat_id, message_id))
    if claim == "unreadable":
        # Couldn't check the Slack copy (registry unreadable): run nothing, keep the buttons.
        try:
            _api("answerCallbackQuery", {"callback_query_id": cq_id, "show_alert": True,
                                         "text": "Couldn't check the Slack copy. Try again in a moment."},
                 timeout=10, token=token)
        except Exception:  # noqa: BLE001
            pass
        return
    if claim == "taken":
        # C4: this card's Slack copy was already used. Run nothing; drop these buttons too.
        for method, body in (("answerCallbackQuery", {"callback_query_id": cq_id, "show_alert": True,
                                                       "text": "Already handled in Slack"}),
                             ("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": message_id,
                                                         "reply_markup": {"inline_keyboard": []}})):
            try:
                _api(method, body, timeout=10, token=token)
            except Exception:  # noqa: BLE001
                pass
        return
    fn = _ACTIONS.get(action)
    if not fn:
        result = {"error": f"unknown action: {action}"}
    else:
        try:
            # Partner cards are bound to the chat they were issued in.
            result = fn(arg, chat_id) if action in ("pgo", "pno") else fn(arg)
            if not isinstance(result, dict):
                result = {"ok": True}
        except Exception as e:  # noqa: BLE001
            result = {"error": str(e)}

    try:  # W2-6 audit trail: the tap already ran — record the outcome, ids only
        import action_log
        who, biz = next(((a, b) for k, a, b in _TAP_AGENT if action.startswith(k)),
                        ("telegram", None))
        action_log.record_result(result, who, f"tap:{action}", business=biz,
                                 trigger="telegram_tap", ref=arg, approval_required=True)
    except Exception:
        pass

    summary = _result_text(action, result)

    # ack the button (clears the spinner)
    try:
        _api("answerCallbackQuery",
             {"callback_query_id": cq_id, "text": summary[:200],
              **({"show_alert": True} if isinstance(result, dict) and result.get("retry") else {})},
             timeout=10, token=token)
    except Exception:  # noqa: BLE001
        pass

    if isinstance(result, dict) and result.get("retry"):
        return        # a transient failure (e.g. outside texting hours): keep the buttons so the owner can tap again

    # append the outcome to the original message so the operator sees what happened
    if chat_id and message_id is not None and message.get("photo"):
        # A photo card (send_photo) has a caption, not text — editMessageText would fail and
        # leave the buttons tappable. Edit the caption and drop the keyboard instead.
        cap = f"{_esc((message.get('caption') or '')[:820])}\n\n{_esc(summary)}".strip()
        if len(cap) > CAPTION_MAX:            # never cut an HTML entity in half
            cap = _esc(summary)[:CAPTION_MAX]
        try:
            _api("editMessageCaption",
                 {"chat_id": chat_id, "message_id": message_id, "caption": cap,
                  "parse_mode": "HTML", "reply_markup": {"inline_keyboard": []}},
                 timeout=10, token=token)
        except Exception:  # noqa: BLE001
            pass
    elif chat_id and message_id is not None:
        orig = message.get("text") or ""
        footer = _esc(summary)   # summary may carry an error string with < > &
        new_text = f"{_esc(orig)}\n\n{footer}" if orig else footer
        try:
            # drop the inline keyboard so the (now-acted) buttons can't be tapped again
            _api("editMessageText",
                 {"chat_id": chat_id, "message_id": message_id, "text": new_text,
                  "parse_mode": "HTML", "reply_markup": {"inline_keyboard": []}},
                 timeout=10, token=token)
        except Exception:  # noqa: BLE001
            pass


# ── agent chat: talk to your AI agents in a separate Telegram chat ────────────
# A second Telegram chat (a group with the bot, or /commands anywhere) becomes a
# direct line to the agents. SECURITY: only the operator's own Telegram account is
# authorized (from_id == TELEGRAM_CHAT_ID, or an explicit TELEGRAM_ALLOWED_IDS entry) —
# so a stranger in the group can't command your CRM. GHL writes (texting a seller)
# still flow back through the gated Approve button, never auto-fired from chat.
_AGENT_CHAT = {"fn": None}                # fn(agent_id, message, history) -> reply str  (REI)
_AGENCY_CHAT = {"fn": None}               # fn(agent_id, message, history) -> reply str  (Dyson/Eco)
_AGENCY_TASK = {"fn": None}               # fn(agent_id, title) -> {reply|error}         (Dyson/Eco /task)
_AGENT_SESS = {}                          # chat_id -> {"agent": str, "history": [...]}  (in-memory)
_AGENT_ALIASES = {"/scout": "scout", "/marcus": "marcus", "/atlas": "atlas",
                  "/dyson": "dyson", "/eco": "eco", "/solomon": "solomon",
                  "/midas": "midas", "/orion": "orion"}
_AGENCY_AGENTS = ("dyson", "eco")         # routed to the agency chat/task backend

# Trigger WORDS — the same switch without the slash, so "solomon, what's the ratio
# situation" or "midas: which product is winning" reaches the right agent. Only fires
# when the name is the FIRST word and is followed by end-of-message, a comma, or a
# colon — so "I told marcus to call" stays plain chat and hits the active agent.
_AGENT_TRIGGER = re.compile(
    r"^(scout|marcus|atlas|dyson|eco|solomon|midas|orion)"
    r"(?:\s*[,:]\s*|\s+[—–-]\s+)(.*)$|"          # dash must be spaced: not "midas-touch"
    r"^(scout|marcus|atlas|dyson|eco|solomon|midas|orion)$",
    re.I | re.S)
_AGENT_NAMES = tuple(_AGENT_ALIASES.values())


def _named_agent(text):
    """HQ only: "Solomon how many tours", or the phone typo "Solomom how…". -> (agent, rest) | None.
    Business chats skip this: their default agent is already right, and a person named Marcus in
    the daycare chat must stay plain chat. Short words need an exact hit ("echo" is not Eco)."""
    first, _, rest = text.strip().partition(" ")
    word = first.strip(",:;.!?").lower()
    hit = [word] if word in _AGENT_NAMES else (
        difflib.get_close_matches(word, _AGENT_NAMES, 1, 0.8) if len(word) >= 5 else [])
    return (hit[0], rest.strip()) if hit else None


# The full crew, one line each — /agents and the unified /help both read from this.
_AGENT_ROSTER = (
    ("marcus", "🤝", "acquisitions — screen a lead, draft a reply, work your GHL"),
    ("scout", "🔭", "lead triage — who to text back first, “audit last week”"),
    ("atlas", "🏠", "underwriting — deal prep, offer anchors, MAO math"),
    ("dyson", "🛠", "agency builds — client website/code edits (plans, you approve)"),
    ("eco", "📣", "agency ads — Meta strategy + analysis (recommends, you launch)"),
    ("solomon", "🏛", "daycare director — ops, enrollment, money, roster, ads"),
    ("midas", "🛒", "dropship director — products, creative + ads, fulfillment"),
    ("orion", "🧭", "HQ chief of staff — system health, API cost, what's down"),
)

# ONE help card. /start, /help, and telegram_ops's /ops entry all land here.
_AGENT_HELP = (
    "<b>FORGE REI OS</b> — your crew, from your phone\n"
    "\n🕹 <b>Agents</b> — pick one, then just chat:\n"
    + "\n".join(f"• <code>/{aid}</code> {emo} {blurb}" for aid, emo, blurb in _AGENT_ROSTER)
    + "\nOr just say the name: “<code>solomon, what's the ratio situation</code>”.\n"
    "• <code>/task fix the hero copy</code> — files a REAL job: lands in that agent's "
    "inbox + the dashboard board, and they act on it on their next run\n"
    "• <code>/agents</code> — the roster · <code>/menu</code> — quick-tap buttons\n"
    "\n☀️ <b>Daily</b>: <code>/today</code> · <code>/done 3</code> · <code>/hot</code> · "
    "<code>/report</code> · <code>/sweep</code> · <code>/proposals</code>\n"
    "\n🤖 <b>Autonomy</b>: <code>/ace</code> (off|shadow|supervised|full) · "
    "<code>/autopilot on|off</code> · <code>/clock</code> in/out kill switch\n"
    "\n⚙️ <b>Direct</b>: <code>/text name: msg</code> · <code>/screen name</code> · "
    "<code>/prep name</code> · <code>/find name</code> · <code>/checkback name</code>\n"
    "\nPlain English works too: “text arthur I can call at 3”.\n"
    "Anything that touches a seller still comes back as a ✅ confirm button first. "
    "<code>/ops</code> = the detailed ops card.\n"
    "\n📂 <b>Business chats</b>: in a group with me, <code>/bind daycare</code> "
    "(agency · wholesale · dropship) — that business's alerts land there. <code>/chats</code> = status."
    "\n\n🤝 <b>Business partners</b>: in a business chat just talk — “create a parent login "
    "for Jane Smith…”. The partner looks it up live; anything that writes comes back as a ✅ card. "
    "HQ talks to Orion (health, API cost, what's down).\n"
    "No AI needed: <code>/status</code> · <code>/starts</code> · <code>/logins name</code> · "
    "<code>/pin name</code> · <code>/board</code>"
)

# Quick-tap reply keyboard (persistent, /menu to show, /menu off to remove). Each label
# maps to an existing command so zero new backend logic runs behind a tap.
_KEYBOARD_MAP = {
    "☀️ today": "/today", "🔥 hot": "/hot", "📊 report": "/report",
    "🕹 agents": "/agents", "🕐 clock": "/clock", "✅ proposals": "/proposals",
}
_KEYBOARD_ROWS = [["☀️ Today", "🔥 Hot", "📊 Report"],
                  ["🕹 Agents", "✅ Proposals", "🕐 Clock"]]

# Native Telegram command menu (the "/" button). Curated — not every alias, just the
# ones worth a menu slot. setMyCommands is best-effort at boot.
_BOT_COMMANDS = [
    ("today", "Today's battle plan"),
    ("hot", "Hot leads to text back now"),
    ("report", "Ops snapshot"),
    ("agents", "The crew roster"),
    ("task", "Hand the active agent a job"),
    ("marcus", "Chat with Marcus (acquisitions)"),
    ("scout", "Chat with Scout (triage)"),
    ("atlas", "Chat with Atlas (underwriting)"),
    ("dyson", "Chat with Dyson (agency builds)"),
    ("eco", "Chat with Eco (agency ads)"),
    ("solomon", "Chat with Solomon (daycare director)"),
    ("midas", "Chat with Midas (dropship director)"),
    ("proposals", "Pending reply approvals"),
    ("clock", "Clock the crew in/out"),
    ("ace", "ACE autonomy mode"),
    ("autopilot", "Re-engage autopilot on/off"),
    ("status", "System health + API cost"),
    ("starts", "Daycare start dates"),
    ("logins", "Daycare login lookup"),
    ("pin", "Reset a daycare PIN (tap to confirm)"),
    ("board", "Solomon's daycare board (top 8 open)"),
    ("orion", "Chat with Orion (HQ health + cost)"),
    ("menu", "Quick-tap buttons"),
    ("help", "Everything in one card"),
]


def register_commands():
    """Publish the native '/' command menu (setMyCommands) for the alerts bot and, if
    configured, the dedicated agent bot. Best-effort — a failure never blocks boot."""
    cmds = [{"command": c, "description": d} for c, d in _BOT_COMMANDS]
    for tok in {_token(), _agent_token()}:
        if not tok:
            continue
        try:
            _api("setMyCommands", {"commands": cmds}, timeout=10, token=tok)
        except Exception as e:  # noqa: BLE001
            _set_error(e)


def register_agent_chat(fn):
    """Wire the REI agent-chat backend. fn(agent_id, message, history) -> reply string.
    The connector points this at agents_chat.chat (marcus/scout/atlas)."""
    _AGENT_CHAT["fn"] = fn


def register_agency_chat(chat_fn, task_fn=None):
    """Wire the AGENCY side (Dyson/Eco). chat_fn(agent_id, message, history) -> reply;
    task_fn(agent_id, title) -> {reply|error} queues a planned task (plan-only, no
    execution — same contract as the Agency dashboard's task queue)."""
    _AGENCY_CHAT["fn"] = chat_fn
    if task_fn:
        _AGENCY_TASK["fn"] = task_fn


def _msg_authorized(from_id):
    """Agent chat is locked to the operator: from_id must equal TELEGRAM_CHAT_ID (their
    own user id) or be in TELEGRAM_ALLOWED_IDS. Any chat is fine as long as the USER is
    authorized — that's what lets a separate group act as the agent chat."""
    from_id = str(from_id or "")
    if not from_id:
        return False
    allowed = _allowed_ids()
    return (from_id in allowed) if allowed else (from_id == _chat_id())


def _send_to(chat_id, text, buttons=None, token=None, reply_markup=None):
    """sendMessage to a specific chat (the agent chat). No dedupe. Never raises.
    `token` lets the dedicated agent bot reply through its own token. `reply_markup`
    (a raw keyboard/remove_keyboard dict) wins over `buttons` (inline keyboard rows).
    Agent-gateway and Mac cards (pgo tokens bound to `chat_id`) come through here, so the
    Slack mirror carries chat_id as the card's origin_chat. reply_markup is Telegram-only."""
    if chat_id and _slack_mode() == "slack":
        return _slack_only("send_to", chat_id=chat_id, text=text, buttons=buttons)
    if not (token or _token()) or not chat_id:
        return {"error": "no chat"}
    payload = {"chat_id": str(chat_id), "text": text[:4000], "parse_mode": "HTML",
               "disable_web_page_preview": True}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    elif buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    try:
        resp = _api("sendMessage", payload, timeout=12, token=token)
        if not isinstance(resp, dict) or not resp.get("ok", False):
            return {"error": "send failed"}
        _mirror("send_to", chat_id=chat_id, text=text, buttons=buttons,
                tg_message_id=(resp.get("result") or {}).get("message_id"), tg_chat_id=str(chat_id),
                tg_bot="agent" if token and token == _agent_token() else None)
        return {"ok": True}
    except Exception as e:  # noqa: BLE001
        _set_error(e)
        return {"error": str(e)}


def _handle_message(msg, reply_token=None):
    """Route an inbound Telegram text to the right agent and reply in the same chat.
    reply_token = which bot answers (the dedicated agent bot passes its own token)."""
    chat = msg.get("chat") or {}
    chat_id = str(chat.get("id", ""))
    from_id = str((msg.get("from") or {}).get("id", ""))
    text = (msg.get("text") or "").strip()
    if not text or not chat_id or not _msg_authorized(from_id):
        return
    low = text.lower()

    def reply_to(t, markup=None):
        return _send_to(chat_id, t, token=reply_token, reply_markup=markup)

    # Quick-tap keyboard labels are just commands in disguise — translate + fall through.
    mapped = _KEYBOARD_MAP.get(low)
    if mapped:
        text, low = mapped, mapped

    if low in ("/start", "/help"):
        reply_to(_AGENT_HELP,
                 markup={"keyboard": _KEYBOARD_ROWS, "resize_keyboard": True,
                         "is_persistent": True} if low == "/start" else None)
        return
    if low in ("/menu", "/menu on"):
        reply_to("Quick taps on. <code>/menu off</code> removes them.",
                 markup={"keyboard": _KEYBOARD_ROWS, "resize_keyboard": True,
                         "is_persistent": True})
        return
    if low == "/menu off":
        reply_to("Quick taps off.", markup={"remove_keyboard": True})
        return
    cmd = re.sub(r"^(/\w+)@\w+", r"\1", low)       # "/bind@Forgelabsxbot daycare" in groups
    if cmd == "/chats":
        chats = _biz_chats()
        lines = ["📂 <b>Business chats</b>"]
        for b in BUSINESSES:
            lines.append(f"{_BIZ_LABEL[b]} — " + ("✅ own chat" if b in chats else "→ HQ (not bound)"))
        lines.append("\nIn a new group with me, type <code>/bind daycare</code> "
                     "(or agency · wholesale · dropship). HQ keeps system alerts + the daily brief.")
        reply_to("\n".join(lines))
        return
    if cmd.startswith("/bind") or cmd.startswith("/unbind"):
        verb, _, biz = cmd.partition(" ")
        biz = biz.strip()
        if biz not in BUSINESSES:
            reply_to("Which business? <code>/bind wholesale</code> · <code>/bind agency</code> · "
                     "<code>/bind daycare</code> · <code>/bind dropship</code>")
            return
        if reply_token and reply_token != _token():
            reply_to("Bind the chat with the alerts bot (@Forgelabsxbot) — it's the one that "
                     "posts alerts. Add it to this group and send the command again.")
            return
        with _LOCK:
            st = _load()
            chats = st.setdefault("bizChats", {})
            if verb == "/unbind":
                chats.pop(biz, None)
            else:
                chats[biz] = {"id": chat_id, "title": str(chat.get("title") or "")[:80],
                              "boundAt": int(time.time())}
            _save(st)
        if verb == "/unbind":
            reply_to(f"{_BIZ_LABEL[biz]} alerts go back to HQ.")
            return
        _AGENT_SESS[chat_id] = {"agent": _BIZ_AGENT[biz], "history": []}
        reply_to(f"✅ This is now the <b>{_BIZ_LABEL[biz]}</b> chat. Its alerts and approve "
                 f"buttons land here; plain messages go to <b>{_BIZ_AGENT[biz].title()}</b>."
                 + ("\n\nTip: make me an admin of this group so I can read plain messages "
                    "(otherwise start them with / or reply to one of mine)."
                    if chat.get("type") in ("group", "supergroup") else ""))
        return
    if low in ("/whoami", "/id"):
        reply_to(f"chat id: <code>{chat_id}</code>\nyour id: <code>{from_id}</code>")
        return
    if low in ("/agents", "/who"):
        cur = (_AGENT_SESS.get(chat_id) or {}).get("agent") or _default_agent(chat_id)
        lines = ["🕹 <b>Your crew</b> — tap one, then just talk:"]
        here = _business_of_chat(chat_id)   # a business chat lists only its own agents
        for aid, emo, blurb in _AGENT_ROSTER:
            if here and _agent_business(aid) != here:
                continue
            now = "  ← active" if aid == cur else ""
            lines.append(f"{emo} <code>/{aid}</code> — {blurb}{now}")
        lines.append("\n<code>/task ...</code> hands the active agent a job.")
        reply_to("\n".join(lines))
        return

    # ACE autonomy control: /ace  (status) · /ace off|shadow|supervised|full
    if low == "/ace" or low.startswith("/ace "):
        parts = low.split()
        try:
            import ace
            if len(parts) == 1:
                st = ace.status()
                reply_to(f"🤖 ACE mode: <b>{str(st.get('mode', 'off')).upper()}</b> · "
                         f"sent today {st.get('sentToday', 0)}\n"
                         "Set with <code>/ace off|shadow|supervised|full</code>")
            else:
                res = ace.set_mode(parts[1])
                if res.get("error"):
                    reply_to("⚠️ " + res["error"])
                else:
                    reply_to(f"🤖 ACE → <b>{str(res.get('mode', '?')).upper()}</b>"
                             + (" — drafts queue for your approval, no auto-send"
                                if res.get("mode") == "shadow" else ""))
        except Exception as e:  # noqa: BLE001
            reply_to("ACE error: " + str(e))
        return

    chat_biz = _business_of_chat(chat_id)

    # Zero-Claude commands (work with credits out): /status · /starts · /logins · /pin · /board
    qcmd, _, qarg = cmd.partition(" ")
    if qcmd in ("/status", "/starts", "/logins", "/pin", "/board"):
        try:
            import telegram_agent
            out = telegram_agent.quick(qcmd, text.partition(" ")[2].strip(), chat_id, chat_biz)
        except Exception as e:  # noqa: BLE001
            out = (f"⚠️ {_esc(str(e))}", [])
        if out:
            reply_to(out[0])
            _send_cards(chat_id, out[1], reply_token)
            return

    # Remote-control ops layer (wholesale): slash commands + plain-English actions (gated
    # sends come back as ✅/❌ confirm buttons). Wholesale only — in its own chat, or in
    # HQ while wholesale has no chat — so "find Seara" in the daycare chat never runs a
    # seller lookup. Returns True when it consumed the message.
    if chat_biz == "wholesale" or (chat_biz is None and "wholesale" not in _biz_chats()):
        try:
            import telegram_ops
            if telegram_ops.route(text, chat_id,
                                  lambda t, b=None: _send_to(chat_id, t, buttons=b,
                                                             token=reply_token)):
                return
        except Exception as e:  # noqa: BLE001
            _set_error(e)

    sess = _AGENT_SESS.setdefault(chat_id, {"agent": _default_agent(chat_id), "history": []})
    # Agent switch via prefix: "/dyson status on the smith site" or just "/atlas".
    switched = False
    for alias, aid in _AGENT_ALIASES.items():
        if low == alias or low.startswith(alias + " "):
            sess["agent"] = aid
            text = text[len(alias):].strip()
            switched = True
            break
    # Same switch by trigger WORD — "solomon, ratios?" / "midas: what's winning".
    if not switched:
        m = _AGENT_TRIGGER.match(text)
        if m:
            sess["agent"] = (m.group(1) or m.group(3)).lower()
            text = (m.group(2) or "").strip()
            switched = True
    if not switched and not chat_biz:      # HQ DM: the name alone is enough, no comma needed
        named = _named_agent(text)
        if named:
            sess["agent"], text = named
            switched = True
    if switched and chat_biz and sess["agent"] == "orion":   # Orion = HQ only (cross-business)
        sess["agent"] = _BIZ_AGENT[chat_biz]
        reply_to(f"Orion works in the HQ chat (health, cost, what's down) — ask him there. "
                 f"This chat is {_BIZ_LABEL[chat_biz]} with <b>{_BIZ_AGENT[chat_biz].title()}</b>.")
        return
    if switched and chat_biz and _agent_business(sess["agent"]) not in (chat_biz, None):
        other = _agent_business(sess["agent"])
        sess["agent"] = _BIZ_AGENT[chat_biz]
        reply_to(f"{_esc(_BIZ_LABEL.get(other, other))} work lives in its own chat — ask there. "
                 f"This chat is {_BIZ_LABEL[chat_biz]} with <b>{_BIZ_AGENT[chat_biz].title()}</b>.")
        return
    if switched:
        aid = sess["agent"]
        if not text:
            reply_to(f"Now talking to <b>{aid.title()}</b>. What do you need?"
                     "\n<code>/task ...</code> files it as a real job — it lands in "
                     "their inbox and they see it on their next run.")
            return
        low = text.lower()

    agent_id = sess["agent"]

    # /task <description> — hand the ACTIVE agent a job. Dyson/Eco queue a planned task
    # (plan-only, approval-gated downstream, same as the Agency dashboard); the REI crew
    # are conversational dispatchers, so their "task" just flows through chat.
    if low == "/task" or low.startswith("/task "):
        title = text[5:].strip()
        if not title:
            reply_to(f"<code>/task what you need done</code> — goes to "
                     f"<b>{agent_id.title()}</b> (active agent).")
            return
        # File it for real: persisted in the hub task store AND broadcast on the agent
        # bus, so the agent picks it up in its own _read_bus_inbox on the next run and
        # it shows on the dashboard board. An assignment is not an action — rule 2 holds.
        # Agency agents keep their own board via _AGENCY_TASK below; routing them through
        # the hub too would file the same task twice.
        filed = False
        if agent_id not in _AGENCY_AGENTS:
            try:
                import agents_hub
                filed = not (agents_hub.send_task(agent_id, title) or {}).get("error")
            except Exception as e:  # noqa: BLE001
                _set_error(e)
        if agent_id in _AGENCY_AGENTS:
            tfn = _AGENCY_TASK.get("fn")
            if not tfn:
                reply_to("Agency tasks aren't wired up yet.")
                return
            try:
                res = tfn(agent_id, title) or {}
            except Exception as e:  # noqa: BLE001
                res = {"error": str(e)}
            if res.get("error"):
                reply_to(f"⚠️ {_esc(str(res['error']))}")
            else:
                plan = ((res.get("task") or {}).get("plan")
                        or res.get("plan") or res.get("reply") or "queued")
                reply_to(f"📋 <b>Queued for {agent_id.title()}</b> — it's on the "
                         f"Agency board.\n{_esc(str(plan)[:1200])}")
            return
        if filed:
            reply_to(f"📥 <b>Filed for {agent_id.title()}</b> — in their inbox, they "
                     f"pick it up on the next run.\n<i>{_esc(title)}</i>")
        text = title          # …and answer it in chat right now too
        low = text.lower()

    # The partner runs on its own thread (named for the agent, so cost_tracker bills it to
    # that agent): a tool loop can take minutes and must not stall ✅ taps, other chats or
    # the poll heartbeat. One turn at a time per chat keeps its history in order.
    threading.Thread(target=_partner_turn, args=(chat_id, agent_id, text, reply_token, from_id),
                     daemon=True, name=agent_id).start()


_CHAT_LOCKS = {}


def _partner_turn(chat_id, agent_id, text, reply_token=None, from_id=""):
    lock = _CHAT_LOCKS.setdefault(chat_id, threading.Lock())
    with lock:
        try:
            _api("sendChatAction", {"chat_id": chat_id, "action": "typing"},
                 timeout=8, token=reply_token)
        except Exception:  # noqa: BLE001
            pass
        sess = _AGENT_SESS.setdefault(chat_id, {"agent": agent_id, "history": []})
        # Shared thread first (dashboard + mobile + Telegram all record into agents_history,
        # and it survives restarts); the in-memory session only when the store is empty.
        try:
            import agents_history
            stored = agents_history.recent_for_context(agent_id)
            hist = stored or list(sess["history"])
        except Exception:  # noqa: BLE001
            agents_history, stored, hist = None, [], list(sess["history"])
        # The business partner: a tool-using agent that reads live data and queues writes as
        # ✅ cards (telegram_agent). The old text-only brains stay as the fallback.
        cards, recorded = [], False
        try:
            import agent_gateway
            import telegram_agent
            # The gateway runs AUTO writes, so only the owner gets it. An allowlisted teammate stays on cards.
            # Stored rows are left for the job to read itself: it needs their `clean` flags for the Mac gate.
            owner = agent_gateway.is_owner(from_id)
            out = (agent_gateway.chat_local(agent_id, text, "telegram", history=None if stored else hist)
                   if owner else None)
            recorded = out is not None                 # that job recorded the turn + sent its cards
            if not out:
                def old_path():
                    return telegram_agent.chat(agent_id, text, hist, chat_id)

                use_grok = False
                if owner and agent_id == "solomon":
                    import daycare_llm
                    use_grok = daycare_llm.mode() != "claude"
                if use_grok:
                    import agents_hub
                    import grok_actions
                    out = grok_actions.owner_chat(lambda: agents_hub._director_system("solomon"), text, old_path,
                                                  agents_hub._history_block(hist))
                else:
                    out = old_path()
            reply, cards = out.get("reply") or "", out.get("cards") or []
            failed = bool(out.get("error"))
        except Exception as e:  # noqa: BLE001
            _set_error(e)
            failed = False
            fn = _AGENCY_CHAT.get("fn") if agent_id in _AGENCY_AGENTS else _AGENT_CHAT.get("fn")
            try:
                reply = fn(agent_id, text, hist) if fn else ""
                recorded = agent_id not in _AGENCY_AGENTS     # _tg_agent_chat records itself
            except Exception as e2:  # noqa: BLE001
                reply, failed = f"({agent_id.title()} hit an error: {e2})", True
        reply = reply or "On it."
        if not failed:   # an outage message is not a conversation turn
            sess["history"].append({"role": "user", "text": text})
            sess["history"].append({"role": "assistant", "text": reply})
            sess["history"] = sess["history"][-12:]
            if agents_history is not None and not recorded:
                try:
                    agents_history.record(agent_id, text, reply, via="telegram")
                except Exception:  # noqa: BLE001
                    pass
        _send_to(chat_id, f"<b>{agent_id.title()}</b>\n{_esc(reply.replace('**', ''))}", token=reply_token)
        _send_cards(chat_id, cards, reply_token)


def _agent_business(agent_id):
    if agent_id == "orion":
        return None                  # HQ — cross-business
    try:
        import telegram_agent
        return telegram_agent.AGENT_BUSINESS.get(agent_id)
    except Exception:  # noqa: BLE001
        return None


def _default_agent(chat_id):
    """A business chat talks to its partner; HQ (and any other chat) talks to Orion."""
    return _BIZ_AGENT.get(_business_of_chat(chat_id)) or "orion"


def _send_cards(chat_id, cards, token=None):
    """One ✅/❌ message per queued write (telegram_agent.card)."""
    if not cards:
        return
    import telegram_agent
    for c in cards:
        text, buttons = telegram_agent.card(c)
        _send_to(chat_id, text, buttons=buttons, token=token)


def _on_partner_result(chat_id, agent_id, text):
    """A ✅ tap ran — the partner sees the outcome on the next turn (and after a restart)."""
    note = f"[owner tapped ✅] {text[:1500]}"
    sess = _AGENT_SESS.setdefault(str(chat_id), {"agent": agent_id, "history": []})
    sess["history"].append({"role": "assistant", "text": note})
    sess["history"] = sess["history"][-12:]
    try:
        import agents_history
        agents_history.record(agent_id, "(tap)", note, via="telegram")
    except Exception:  # noqa: BLE001
        pass


try:
    import telegram_agent as _ta
    _ta._ON_RESULT["fn"] = _on_partner_result
except Exception:  # noqa: BLE001
    pass


# ── public: the long-poll loop ────────────────────────────────────────────────
def run_forever():
    """getUpdates long-poll: consume callback_query updates, authorize, dispatch.
    Returns immediately (no busy spin) when not configured. NEVER raises out."""
    if not configured():
        return
    while True:
        forge_heartbeat.beat("telegram", 70, "Telegram poll")
        try:
            with _LOCK:
                offset = _load().get("offset", 0)
            params = urllib.parse.urlencode({
                "timeout": 50,
                "offset": offset + 1,
                "allowed_updates": json.dumps(["callback_query", "message"]),
            })
            token = _token()
            if not token:
                return
            url = f"{API_BASE}/bot{token}/getUpdates?{params}"
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=60) as r:
                resp = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:  # noqa: BLE001
            _set_error(f"getUpdates {e.code}")
            time.sleep(3)
            continue
        except Exception as e:  # noqa: BLE001
            _set_error(e)
            time.sleep(3)
            continue

        if not isinstance(resp, dict) or not resp.get("ok"):
            time.sleep(3)
            continue
        results = resp.get("result")
        if not isinstance(results, list):
            time.sleep(3)
            continue

        for update in results:
            if not isinstance(update, dict):
                continue
            uid = update.get("update_id")
            # ADVANCE + PERSIST OFFSET FIRST, then dispatch. At-most-once: if the action
            # (an outbound SMS approval) runs and the process crashes, the update is already
            # consumed and won't be re-fetched + re-sent. (Marcus.approve is also idempotent
            # — it pops the proposal — so a same-batch retry can't double-text either.)
            if isinstance(uid, int):
                with _LOCK:
                    st = _load()
                    if uid > st.get("offset", 0):
                        st["offset"] = uid
                        _save(st)
            try:
                cq = update.get("callback_query")
                if isinstance(cq, dict):
                    _handle_callback(cq, token=token)
                mensaje = update.get("message")
                if isinstance(mensaje, dict):
                    _handle_message(mensaje)
            except Exception as e:  # noqa: BLE001
                _set_error(e)   # one bad update can't kill the loop


def agent_bot_configured():
    return bool(_agent_token())


_AGENT_LOOP = {"started": False, "polls": 0, "lastError": None, "lastMsgFrom": None}


def run_agent_bot_forever():
    """Long-poll the DEDICATED agent bot (TELEGRAM_AGENT_BOT_TOKEN). Every DM goes straight
    to the agents and is answered through this bot. Separate offset so it never collides
    with the alerts bot. Returns immediately if no agent bot is configured. NEVER raises."""
    if not _agent_token():
        _AGENT_LOOP["lastError"] = "no agent token at start"
        return
    _AGENT_LOOP["started"] = True
    while True:
        _AGENT_LOOP["polls"] += 1
        forge_heartbeat.beat("telegram_agent", 70, "Telegram agent bot",
                             error=_AGENT_LOOP.get("lastError"))
        try:
            with _LOCK:
                offset = _load().get("agentOffset", 0)
            token = _agent_token()
            if not token:
                return
            params = urllib.parse.urlencode({
                "timeout": 50,
                "offset": offset + 1,
                "allowed_updates": json.dumps(["callback_query", "message"]),
            })
            url = f"{API_BASE}/bot{token}/getUpdates?{params}"
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=60) as r:
                resp = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:  # noqa: BLE001
            _AGENT_LOOP["lastError"] = f"HTTP {e.code}"
            _set_error(f"agent getUpdates {e.code}")
            time.sleep(3)
            continue
        except Exception as e:  # noqa: BLE001
            _AGENT_LOOP["lastError"] = str(e)[:120]
            _set_error(e)
            time.sleep(3)
            continue

        if not isinstance(resp, dict) or not resp.get("ok"):
            time.sleep(3)
            continue
        results = resp.get("result")
        if not isinstance(results, list):
            time.sleep(3)
            continue
        # A successful round-trip clears the latched error — otherwise one transient
        # blip (a boot-time blip, a momentary network hiccup) pins the heartbeat red
        # forever even after polling has long since recovered.
        _AGENT_LOOP["lastError"] = None

        for update in results:
            if not isinstance(update, dict):
                continue
            uid = update.get("update_id")
            if isinstance(uid, int):
                with _LOCK:
                    st = _load()
                    if uid > st.get("agentOffset", 0):
                        st["agentOffset"] = uid
                        _save(st)
            try:
                cq = update.get("callback_query")
                if isinstance(cq, dict):
                    _handle_callback(cq, token=token, agent_chat=True)
                mensaje = update.get("message")
                if isinstance(mensaje, dict):
                    _handle_message(mensaje, reply_token=token)
            except Exception as e:  # noqa: BLE001
                _set_error(e)
