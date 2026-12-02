"""Daycare LLM router: one door for every daycare draft / chat call.

FORGE_DAYCARE_LLM (env), default `claude`:
  claude  today's behaviour: review_agent._claude, nothing else touched.
  shadow  Claude answers and is returned. Grok is asked too, on a daemon thread; its text is only
          appended to marcus_state/daycare_llm_shadow.jsonl for the owner to compare. Never returned.
  grok    Grok answers (a logged-in grok.com tab driven by the `browser-harness` CLI). On failure,
          records the outage (events(), on_fallback hook) and falls back to Claude by default.

FORGE_GROK_TIMEOUT (default 120 s) is how long one Grok reply may take to settle; the harness process
gets that + 60 s. The "brief" bot reads FORGE_GROK_TIMEOUT_BRIEF instead (default 240 s): its prompt is big
and one real ask took 122.6 s. Every other bot keeps FORGE_GROK_TIMEOUT.

FORGE_DAYCARE_FALLBACK=none raises GrokUnavailable on a Grok failure in grok mode.

Grok is not an Anthropic call, so it does not go through review_agent's model gate; the Claude path
still does. One Grok call per bot at a time (per-bot lock), and each bot has its own browser-harness
daemon (BU_NAME=grok-<bot>) so one bot's tab never clobbers another's.

Public API: mode, fallback_on, draft, chat, health, events, strip_stop, on_fallback, GrokLoggedOut,
GrokHostUnreachable, GrokUnavailable, _grok_ask.
"""
from __future__ import annotations

import collections
import json
import os
import re
import subprocess
import threading
import uuid
import time
from http.client import HTTPException
from pathlib import Path
from urllib.request import urlopen

import forge_atomic
import review_agent

HERE = Path(__file__).parent
SHADOW_FILE = HERE / "marcus_state" / "daycare_llm_shadow.jsonl"
MODES = ("claude", "shadow", "grok")
on_fallback = None                         # optional hook: callable(reason: str), called on every fallback
_EVENTS = collections.deque(maxlen=50)     # ponytail: in-memory only; resets on restart, 24h count too
_LOCKS = {}
_PROBES = {}                               # bot -> (time, ok, detail); health() reuses it for 60 s
_PROBE_TTL = 60
_ASK_FAILURE_TTL = 3600


class GrokLoggedOut(RuntimeError):
    """grok.com shows a login wall instead of the composer."""


class GrokHostUnreachable(RuntimeError):
    """Chrome's configured CDP endpoint did not answer."""


class GrokUnavailable(RuntimeError):
    """Grok failed and Claude fallback is disabled."""


def mode():
    m = os.environ.get("FORGE_DAYCARE_LLM", "claude").strip().lower()
    return m if m in MODES else "claude"


def claude_needed():
    """False only when Grok is the sole writer (mode grok, fallback none): no Anthropic key or credit is required then."""
    return not (mode() == "grok" and not fallback_on())


def fallback_on():
    return os.environ.get("FORGE_DAYCARE_FALLBACK", "claude").strip().lower() != "none"


# A parent-facing text never carries an opt-out line (project rule). Grok may add one on its own.
_STOP_RE = re.compile(r"""\s*[(\[]?\b(?:reply|text|respond|send)\s+(?:with\s+)?["'“]?STOP["'”]?\b[^.!?\n]*[.!?)\]]?""",
                      re.I)


def strip_stop(text):
    return _STOP_RE.sub("", text or "").strip()


# ── events (fallbacks + shadow errors) ────────────────────────────────────────
def _event(kind, reason, bot):
    _EVENTS.append({"t": time.time(), "kind": kind, "reason": str(reason)[:200], "bot": bot})


def events():
    return list(_EVENTS)


def _fallback(reason, bot):
    _event("fallback", reason, bot)
    hook = on_fallback
    if callable(hook):
        try:
            hook(str(reason)[:200])
        except Exception:  # noqa: BLE001 - an alert hook must never break a reply
            pass


# ── Grok transport (browser-harness CLI) ──────────────────────────────────────
_COMPOSER = 'div.ProseMirror[contenteditable="true"], .ProseMirror, div[contenteditable="true"]'
_SCROLLER = '[data-testid="bot-transcript-scroller"]'
_USERMSG = '[data-testid="user-message"]'

_ASK = '''
import json, re, time
url, prompt, limit, comp, rsel, umsg, nonce = {url}, {prompt}, {limit}, {comp}, {rsel}, {umsg}, {nonce}
tid = new_tab(url)
try:
    wait_for_load()
    t0 = time.time()
    while time.time() - t0 < 20 and not js("!!document.querySelector(" + json.dumps(comp) + ")"):
        wait(1)
    if not js("!!document.querySelector(" + json.dumps(comp) + ")"):
        body = js("document.body.innerText") or ""
        print("GROK_LOGGED_OUT" if re.search(r"sign in|log in|sign up", body, re.I) else "GROK_NO_COMPOSER")
    else:
        js("document.querySelector(" + json.dumps(comp) + ").focus()")
        # grok only renders the last few bubbles, so a rising bubble COUNT never shows up in a long chat:
        # we sent it when the newest user bubble carries our request id (bubbles keep the START of long text).
        seen_js = ("(function(){{var u=document.querySelectorAll(" + json.dumps(umsg) + ");if(!u.length)return false;"
                   "return (u[u.length-1].innerText||'').indexOf(" + json.dumps(nonce) + ")>=0}})()")
        for i in range(0, len(prompt), 1500):   # one huge insert times out in the editor; chunks do not
            js("document.execCommand('insertText', false, " + json.dumps(prompt[i:i + 1500]) + ")")
        prev_len = -1   # a long insert keeps rendering after execCommand returns: Enter too early is swallowed
        for _ in range(40):
            wait(1)
            cur_len = js("(document.querySelector(" + json.dumps(comp) + ").innerText||'').length") or 0
            if cur_len and cur_len == prev_len:
                break
            prev_len = cur_len
        sent = False   # a message grok refused (too long) must never be answered with its previous reply
        for attempt in range(2):
            press_key("Enter")
            for _ in range(20 if attempt == 0 else 12):
                wait(1)
                if js(seen_js):
                    sent = True
                    break
            if sent:
                break
        if not sent:
            print("GROK_NOT_SENT")
        else:
            # reply = everything in the transcript after OUR newest message (grok truncates long user text, so
            # we never match on its content); drop the live status lines grok shows while it works.
            last_js = ("(function(){{var sc=document.querySelector(" + json.dumps(rsel) + ");if(!sc)return '';"
                       "var u=sc.querySelectorAll(" + json.dumps(umsg) + ");if(!u.length)return '';"
                       "var r=document.createRange();r.setStartAfter(u[u.length-1]);r.setEnd(sc,sc.childNodes.length);"
                       "return r.toString()}})()")
            t0, prev, same, out = time.time(), "", 0, ""
            while time.time() - t0 < limit:
                wait(1)
                cur = "\\n".join(l for l in (js(last_js) or "").splitlines()
                                if l.strip() and l.strip() not in ("Working", "Thinking", "Show more")).strip()
                same = same + 1 if cur and cur == prev else 0
                prev = cur
                if same >= 3:
                    out = cur
                    break
            print("<<<GROK_REPLY" if out else "GROK_TIMEOUT")
            if out:
                print(out)
                print("GROK_REPLY>>>")
finally:
    close_tab(tid)
'''

_PROBE = '''
import json, re, time
url, comp = {url}, {comp}
tid = new_tab(url)
try:
    wait_for_load()
    t0 = time.time()
    while time.time() - t0 < 15 and not js("!!document.querySelector(" + json.dumps(comp) + ")"):
        wait(1)
    has = bool(js("!!document.querySelector(" + json.dumps(comp) + ")"))
    body = js("document.body.innerText") or ""
    print("PROBE " + json.dumps({{"composer": has, "login": bool(re.search(r"sign in|log in|sign up", body, re.I))}}))
finally:
    close_tab(tid)
'''


def _url(bot):
    v = os.environ.get("FORGE_GROK_URL_" + bot.upper())
    if v:
        return v
    try:  # marcus_state is git-ignored and never web-served; step C copies this file to the box
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "marcus_state", "grok_bots.json")) as f:
            return json.load(f).get(bot) or "https://grok.com/"
    except (OSError, ValueError):
        return "https://grok.com/"


def _lock(bot):
    return _LOCKS.setdefault(bot, threading.Lock())


def _harness(script, bot, timeout):
    env = {**os.environ, "BU_NAME": "grok-" + bot}
    cdp = env.get("FORGE_GROK_CDP_" + bot.upper()) or env.get("BU_CDP_URL")
    if cdp:
        env["BU_CDP_URL"] = cdp
        try:
            # ponytail: discovery checks host reachability; the page probe checks login.
            with urlopen(cdp.rstrip("/") + "/json/version", timeout=3):
                pass
        except (OSError, HTTPException, ValueError):
            raise GrokHostUnreachable("grok host unreachable") from None
    r = subprocess.run(["browser-harness"], input=script, text=True, capture_output=True, timeout=timeout,
                       env=env)
    if r.returncode != 0:
        raise RuntimeError("browser-harness exit %s: %s" % (r.returncode, (r.stderr or r.stdout)[-200:]))
    return r.stdout


_PII = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+|\+?\d[\d\s().-]{8,}\d")


def _leaks(text, *sources):
    """First email or 10+ digit number in `text` that is not in `sources` (what we sent), else ''.
    ponytail: catches phones/emails only; a name from another family is not detectable here, so every draft stays owner-tap."""
    src = " ".join(x or "" for x in sources)
    raw, digits = src.lower(), re.sub(r"\D", "", src)
    for m in _PII.finditer(text or ""):
        t = m.group(0)
        if "@" in t:
            if t.lower() not in raw:
                return t
        else:
            d = re.sub(r"\D", "", t)
            if len(d) >= 10 and d not in digits:
                return t
    return ""


_LAST = {}   # bot -> {"t": epoch, "ok": bool, "err": short text, "ms": int}: the dashboard's "last used" per bot
LAST_FILE = HERE / "marcus_state" / "grok_last.json"   # survives a restart; display only, never feeds health()
_PERSISTED = None                                      # bot -> record loaded from LAST_FILE (None = not loaded yet)
_PLOCK = threading.Lock()
_FLUSH_EVERY = 5                                       # seconds between disk writes, unless a bot's ok flips
_FLUSHED = {"at": 0.0}


def last():
    """In-memory asks since this process started. health() and the audit read this, never the disk copy."""
    return {k: dict(v) for k, v in _LAST.copy().items()}


def _load():
    global _PERSISTED
    if _PERSISTED is None:
        out = {}
        try:
            with open(forge_atomic.guard_state_path(LAST_FILE)) as f:
                for bot, v in json.load(f).items():
                    if isinstance(v, dict) and isinstance(v.get("t"), (int, float)) and isinstance(v.get("ok"), bool):
                        ms = v.get("ms")
                        out[str(bot)] = {"t": float(v["t"]), "ok": v["ok"], "err": str(v.get("err") or "")[:120],
                                         "ms": ms if isinstance(ms, int) else None}
        except Exception:  # noqa: BLE001 - missing, corrupt or odd-shaped file: start empty
            pass
        _PERSISTED = out
    return _PERSISTED


def last_persisted(now=None):
    """Last ask per bot from before the last restart, for display only: {bot: {t, ok, err, ms, persisted: True, ageSec}}.
    Bots asked since this process started are left out (last() has the fresher record)."""
    now = now or time.time()
    with _PLOCK:
        disk = dict(_load())
    return {b: {**v, "persisted": True, "ageSec": max(0, int(now - v["t"]))} for b, v in disk.items() if b not in _LAST}


def _record(bot, ok, err, ms):
    """Remember one ask in memory, and best-effort on disk. Never raises into the ask path."""
    prev = _LAST.get(bot)
    rec = _LAST[bot] = {"t": time.time(), "ok": ok, "err": err, "ms": ms}
    try:
        with _PLOCK:
            prev = prev or _load().get(bot)
            if not (prev is None or prev["ok"] != ok) and rec["t"] - _FLUSHED["at"] < _FLUSH_EVERY:
                return   # ponytail: an ask inside the throttle window is only on disk after the next write; ceiling 5 s of loss
            _FLUSHED["at"] = rec["t"]
            snap = {**_load(), **{b: dict(v) for b, v in _LAST.copy().items()}}
            for v in snap.values():
                v["err"] = _PII.sub("[x]", str(v.get("err") or ""))[:120]   # no phone or email in a status file
            forge_atomic.atomic_write_json(forge_atomic.guard_state_path(LAST_FILE), snap)
    except Exception:  # noqa: BLE001 - status bookkeeping must never fail a parent reply
        pass


def _grok_ask(system, user, bot="parents", timeout=None, *, allow_connectors=False):
    """Ask grok.com (the bot's own tab) and return the reply text. Raises on anything but a reply."""
    t0 = time.time()
    try:
        text = _grok_ask_raw(system, user, bot, timeout, allow_connectors=allow_connectors)
    except Exception as e:  # noqa: BLE001 - recorded, then re-raised for the caller's fallback policy
        _record(bot, False, f"{type(e).__name__}: {e}"[:120], int((time.time() - t0) * 1000))
        raise
    _record(bot, True, "", int((time.time() - t0) * 1000))
    return text


def _grok_ask_raw(system, user, bot="parents", timeout=None, *, allow_connectors=False):
    env, default = ("FORGE_GROK_TIMEOUT_BRIEF", 240) if bot == "brief" else ("FORGE_GROK_TIMEOUT", 120)
    timeout = timeout or int(os.environ.get(env) or default)
    connectors = os.environ.get("FORGE_GROK_CONNECTORS", "").strip() if bot == "owner" and allow_connectors else ""
    # ponytail: connectors are account-level. This prefix only instructs the model.
    actions = (f"You may use only these connectors to READ: {connectors}. "
               "Never send, charge, post, delete or deploy with them. " if connectors else
               "Do not take any action on your computer. "
               "Never use any connector or tool on this account (Gmail, Slack, Stripe, GoHighLevel, "
               "DigitalOcean, Vercel, GitHub, X, web search). They are not yours. ")
    iso = ("NEW REQUEST. Forget every earlier message and family in this chat. Use ONLY the text below. "
           + actions + "Do not open links, search the web or run code.\n\n")
    nonce = "req-" + uuid.uuid4().hex[:10]
    prompt = "REQUEST ID " + nonce + ". " + iso + (system + "\n\n---\n\n" if system else "") + user
    cap = int(os.environ.get("FORGE_GROK_MAX_PROMPT") or 60000)
    if len(prompt) > cap:
        raise RuntimeError("prompt too long for grok (%d > %d chars)" % (len(prompt), cap))
    script = _ASK.format(url=json.dumps(_url(bot)), prompt=json.dumps(prompt, ensure_ascii=False),
                         limit=timeout, comp=json.dumps(_COMPOSER), nonce=json.dumps(nonce),
                         rsel=json.dumps(os.environ.get("FORGE_GROK_REPLY_SEL") or _SCROLLER), umsg=json.dumps(_USERMSG))
    for attempt in range(2):   # the editor sometimes times out on a long insert: one fresh tab, one more try
        with _lock(bot):
            try:
                out = _harness(script, bot, timeout + 60)
            except RuntimeError as e:
                if attempt == 0 and "timed out" in str(e):
                    continue
                raise
        if "GROK_NOT_SENT" in out and attempt == 0:
            continue
        break
    if "GROK_LOGGED_OUT" in out:
        raise GrokLoggedOut("grok.com shows a login wall for bot %s" % bot)
    if "GROK_NOT_SENT" in out:
        raise RuntimeError("grok did not accept the message (too long?)")
    if "GROK_NO_COMPOSER" in out:
        raise RuntimeError("grok.com composer not found")
    if "GROK_TIMEOUT" in out:
        raise TimeoutError("grok reply did not settle in %ss" % timeout)
    m = re.search(r"<<<GROK_REPLY\n(.*?)\nGROK_REPLY>>>", out, re.S)
    text = (m.group(1) if m else "").strip()
    if not text:
        raise RuntimeError("empty grok reply")
    leak = _leaks(text, system, user)
    if leak:   # the bot's chat is one running thread: a phone/email we never sent means another family leaked in
        raise RuntimeError("grok reply carried contact data not in the request")
    return text


def _probe(bot):
    """-> (ok, detail): the grok.com composer is present and not behind a login wall."""
    if not _lock(bot).acquire(timeout=2):
        cached = _PROBES.get(bot)
        return (cached[1], "busy (last: %s)" % cached[2]) if cached else (False, "busy, no probe yet")
    try:
        out = _harness(_PROBE.format(url=json.dumps(_url(bot)), comp=json.dumps(_COMPOSER)), bot, 45)
    finally:
        _lock(bot).release()
    m = re.search(r"^PROBE (\{.*\})$", out, re.M)
    if not m:
        return False, "no probe result"
    p = json.loads(m.group(1))
    ok = bool(p["composer"]) and not (p["login"] and not p["composer"])
    return ok, "ok" if ok else ("logged out" if p["login"] else "composer missing")


# ── routing ───────────────────────────────────────────────────────────────────
def _key():
    import daycare_director
    return daycare_director._solomon_key() or review_agent._api_key()


def _ask_claude(system, user, max_tokens, effort, model, key):
    key = key or _key()
    if not key:
        raise RuntimeError("no Anthropic key for the daycare desk")
    return review_agent._claude(key, system, user, max_tokens=max_tokens, model=model, effort=effort or "low")


def _shadow(system, user, bot, claude_text):
    t0, grok_text, err = time.time(), "", ""
    try:
        grok_text = _grok_ask(system, user, bot)
    except Exception as e:  # noqa: BLE001
        err = "%s: %s" % (type(e).__name__, str(e)[:160])
        _event("shadow_error", err, bot)
    row = {"ts": t0, "bot": bot, "user_len": len(user), "claude_text": claude_text,
           "grok_text": grok_text, "grok_ms": int((time.time() - t0) * 1000), "err": err}
    try:
        path = forge_atomic.guard_state_path(SHADOW_FILE)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as f:                   # ponytail: plain append; one short line per call
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _route(system, user, bot, ask_claude):
    m = mode()
    if m == "grok":
        try:
            text = (_grok_ask(system, user, bot) or "").strip()
            if not text:
                raise RuntimeError("empty grok reply")
            return text
        except Exception as e:  # noqa: BLE001 - apply fallback policy to any Grok failure
            reason = f"{type(e).__name__}: {e}"
            if not fallback_on():
                _fallback(f"NoFallback: {reason}", bot)
                raise GrokUnavailable(f"grok down, no fallback: {reason[:160]}") from e
            _fallback(reason, bot)
            return ask_claude()
    out = ask_claude()
    if m == "shadow":
        threading.Thread(target=_shadow, args=(system, user, bot, out), daemon=True).start()
    return out


def draft(system, user, max_tokens=900, effort=None, model=None, bot="parents", key=None):
    """The model's raw text (the caller parses it). Same return as review_agent._claude."""
    return _route(system, user, bot, lambda: _ask_claude(system, user, max_tokens, effort, model, key))


def chat(system, user, max_tokens=600, bot="parents"):
    """Plain text for dashboard / Slack chat."""
    return str(_route(system, user, bot,
                      lambda: _ask_claude(system, user, max_tokens, "low", review_agent.SMART_MODEL, None)) or "")


def health():
    """Never raises. Recent ask failures count against health without a page probe for that bot."""
    m = mode()
    out = {"mode": m, "grok": {"ok": False, "detail": "not used (mode=claude)", "bots": {}},
           "claude": False, "fallback": "claude" if fallback_on() else "none", "fallbacks_24h": 0}
    try:
        out["claude"] = bool(_key())
    except Exception:  # noqa: BLE001
        pass
    try:
        out["fallbacks_24h"] = sum(1 for e in _EVENTS if e["kind"] == "fallback" and e["t"] > time.time() - 86400)
        if m != "claude":
            cutoff = time.time() - _ASK_FAILURE_TTL
            failed = {bot for bot, ask in last().items() if ask["ok"] is False and ask["t"] > cutoff}
            bots, details = {}, []
            for bot in [b.strip() for b in os.environ.get("FORGE_GROK_BOTS", "parents,owner").split(",") if b.strip()]:
                if bot in failed:
                    bots[bot] = False
                    continue
                cached = _PROBES.get(bot)
                if not cached or time.time() - cached[0] > _PROBE_TTL:
                    try:
                        ok, detail = _probe(bot)
                    except GrokHostUnreachable:
                        ok, detail = False, "host unreachable"
                    except Exception as e:  # noqa: BLE001
                        ok, detail = False, "%s: %s" % (type(e).__name__, str(e)[:100])
                    _PROBES[bot] = cached = (time.time(), ok, detail)
                bots[bot] = cached[1]
                details.append("%s: %s" % (bot, cached[2]))
            details.extend(f"{bot}: last ask failed" for bot in sorted(failed))
            out["grok"] = {"ok": bool(bots) and all(bots.values()) and not failed,
                           "detail": "; ".join(details), "bots": bots}
    except Exception as e:  # noqa: BLE001
        out["grok"]["detail"] = "health error: %s" % str(e)[:100]
    return out
