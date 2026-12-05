"""review_agent.py — weekly AI review for FORGE REI OS.

Spins up several focused analysts IN PARALLEL (concurrent Claude calls), each
examining one angle of the message analytics, then a synthesizer merges them into
(1) a human report and (2) a rewritten "Marcus playbook" that closes the learning
loop — Marcus loads that playbook into his reply-draft prompt.

Writes both into the Obsidian brain vault (Log/ + Skills/marcus-playbook.md).
Needs ANTHROPIC_API_KEY; without it returns {needsKey: true} and the UI prompts for it.
"""

import json
import logging
import socket
import os
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import brain_io
import forge_atomic

HERE = Path(__file__).resolve().parent
STATE_DIR = HERE / "marcus_state"
STATE_DIR.mkdir(exist_ok=True)
LATEST_FILE = STATE_DIR / "review_latest.json"
# ── Model policy (cost) ────────────────────────────────────────────────────────
# Two tiers, and nothing above them. Scoring, triage, screening, parsing, summaries and plain
# chat lookups run on FAST (Haiku 5.5, $0.10/$0.50 per M up to a 100K prompt). Anything that
# reaches a parent, seller or client, drives a money decision, or is a plan or a brief runs on
# SMART (Sonnet 5.5, $2/$10). Both use adaptive thinking at an explicit effort. Anything that
# doesn't name a model gets FAST, so a forgotten call site is cheap by default.
# ALLOWED_MODELS is the whole list. Any other id, from env or code, becomes SMART_MODEL with a
# warning: at import for the knobs below, and in claude_urlopen for everything else. A bad env
# var never downs an agent and never reaches Opus or Fable.
_SONNET = "claude-sonnet-5-5"
ALLOWED_MODELS = ("claude-haiku-5-5", _SONNET)
_LOG = logging.getLogger("forge.models")


def allowed_model(model, fallback=None):
    """`model` when it is on the allowlist, else SMART_MODEL with a logged warning."""
    if model in ALLOWED_MODELS:
        return model
    use = fallback or SMART_MODEL
    _LOG.warning("model %r is not on the allowlist, using %s", model, use)
    return use


SMART_MODEL = allowed_model(os.environ.get("FORGE_SMART_MODEL", _SONNET), _SONNET)
FAST_MODEL = allowed_model(os.environ.get("FORGE_FAST_MODEL", "claude-haiku-5-5"))
MODEL = allowed_model(os.environ.get("FORGE_REVIEW_MODEL", FAST_MODEL))
HAIKU_MODEL = allowed_model(os.environ.get("FORGE_HAIKU_MODEL", FAST_MODEL))   # legacy name for FAST
# Seller-reply drafts (marcus_engine._ai_draft) — the money moment.
DRAFT_MODEL = allowed_model(os.environ.get("FORGE_DRAFT_MODEL", SMART_MODEL))


def self_improve_on():
    """Master switch for every automatic learn()/playbook-rewrite loop. OFF by default:
    agents keep using their current playbooks; the manual "Learn" buttons still work.
    FORGE_SELF_IMPROVE=1 brings the scheduled reflection back (it is a real recurring bill)."""
    return os.environ.get("FORGE_SELF_IMPROVE", "0") != "0"


# Adaptive thinking + output_config.effort exist only on these families. Older ids
# (sonnet-4-5, haiku-4-5) 400 on effort; the allowlist keeps those from being sent at all.
_ADAPTIVE = ("haiku-5", "sonnet-5", "opus-5", "opus-4-6", "opus-4-7", "opus-4-8", "fable", "mythos")
# Thinking tokens count against max_tokens, so each caller's output budget gets this on
# top (billed only if used). Effort: "low" = every Haiku call, chat, drafts, extraction,
# directives; "medium" = Sonnet briefs, playbook rewrites, underwriting (Sonnet 5 medium ~=
# Sonnet 4.6 high). Never omit it: Sonnet 5 with no effort runs adaptive at "high", Haiku 5.5
# at "medium".
_THINK_HEADROOM = {"low": 2048, "medium": 6144}


def thinking_params(model, max_tokens, effort="low"):
    """Request fields for `model`: max_tokens (+ thinking headroom) and, on models that
    support it, adaptive thinking at `effort`. Older models get max_tokens unchanged."""
    if not any(f in (model or "") for f in _ADAPTIVE):
        return {"max_tokens": max_tokens}
    return {"max_tokens": max_tokens + _THINK_HEADROOM.get(effort, _THINK_HEADROOM["low"]),
            "thinking": {"type": "adaptive"}, "output_config": {"effort": effort}}


def call_timeout(max_tokens, floor=90):
    # ponytail: sized for the whole budget at a slow ~40 tok/s. Output speed is not
    # measured on the box; tighten it once the Costs tab shows real latencies.
    return max(floor, max_tokens // 40)
# Below this, a cached system prompt wouldn't hit Anthropic's minimum (512 tokens on Haiku 5.5
# and Sonnet 5.5) anyway — skip the wrapper for tiny prompts. Near the line it is a silent no-op.
_CACHE_MIN_CHARS = 1200


def _api_key():
    key = os.environ.get("ANTHROPIC_API_KEY")
    if key:
        return key
    import agent_env   # master.env ANTHROPIC_API_KEY__WHOLESALE; ghl.env is not read for keys
    v = agent_env.load_agent_env("WHOLESALE").get("ANTHROPIC_API_KEY", "")
    return v if v and not v.startswith("sk-ant-...") else None


def _ai_health(ok, code=None, msg=None, key=None):
    """Stamp the shared AI-dependency signal (forge_heartbeat.ai_*). Heartbeats wrap
    loops, not Claude calls — this is what lets a credit/auth outage show red. `key` is
    fingerprinted (never stored) so one revoked key can't mask or be masked by another.
    Never raises into the caller."""
    try:
        import forge_heartbeat
        forge_heartbeat.ai_ok(key) if ok else forge_heartbeat.ai_fail(code, msg, key)
    except Exception:
        pass


# Transient Claude failures (overload / rate limit / gateway / network) retry; credit,
# auth and bad-request errors (400/401/403, anything not listed) raise on the first try so
# hard-down is marked immediately. Health is stamped ONCE per logical call by the caller:
# a retried-then-successful call = one ai_ok, zero ai_fail (a swallowed 529 never counts).
_RETRY_CODES = {429, 500, 502, 503, 529}
# ponytail: fixed 2s/5s, no Retry-After / jitter. Ceiling: +7s on an HTTP-error bad day,
# but a timeout retries too, so worst case is 3 x timeout + 7s. Add Retry-After if 429s persist.
_RETRY_BACKOFF = (2, 5)


# --- AI circuit breaker (2026-09-30) -------------------------------------------------
# Billing/auth outages are hard-down for a KEY (forge_heartbeat.ai_health). Before this, every
# loop kept hammering Anthropic anyway (~1,440 failed Sonnet calls/day from one lane alone).
# Now: while a key is hard-down, claude_urlopen fails FAST (no network) and lets exactly ONE
# probe through per _PROBE_SEC; a successful probe -> ai_ok() clears hardBy -> breaker closes.
# Replacing the key changes its fingerprint, so a new key is never blocked.
# ponytail: per-process probe clock (a restart probes once at boot, fine). FORGE_AI_PROBE_SEC=0 disables.
_CIRCUIT_MARK = "[circuit open]"
_PROBE_AT = {}
_PROBE_LOCK = threading.Lock()


def _probe_sec():
    try:
        return int(os.environ.get("FORGE_AI_PROBE_SEC", "900"))
    except ValueError:
        return 900


class AICircuitOpen(urllib.error.HTTPError):
    """Raised instead of calling Anthropic while a key is hard-down. An HTTPError (400, with
    an Anthropic-shaped body) so every existing `except HTTPError` still reads the real
    reason; forge_heartbeat.ai_fail ignores it (no phantom failures inflating failStreak)."""


def _req_key(req):
    for k, v in req.header_items():
        if k.lower() == "x-api-key":
            return v
    return None


def paid_ai_off():
    """FORGE_PAID_AI=0: no paid Anthropic call ever leaves this box (Grok bots do the AI work).
    Every Anthropic request passes claude_urlopen, so this one switch covers them all."""
    return os.environ.get("FORGE_PAID_AI", "1").strip() == "0"


def ai_blocked(key=None, now=None):
    """True while the breaker is open (hard-down AND probed < _PROBE_SEC ago). Does NOT
    consume the probe, so a loop can skip its whole sweep (GHL reads included) and still
    wake up in time to be the one that probes. key=None -> fleet view."""
    if paid_ai_off():
        return True
    try:
        import forge_heartbeat
        gap = _probe_sec()
        h = forge_heartbeat.ai_health()
        if gap <= 0 or not h.get("hard"):
            return False
        now = now or time.time()
        hb = h.get("hardBy") or {}
        fps = [forge_heartbeat._ai_fp(key)] if key else list(hb)
        if key and fps[0] not in hb:
            return False
        return all(now - _PROBE_AT.get(f, 0) < gap for f in fps)
    except Exception:  # noqa: BLE001 — a breaker bug must never block a healthy call
        return False


def _circuit_gate(req):
    """Raise AICircuitOpen when the key is hard-down and a probe already ran recently;
    otherwise (healthy, or this call IS the probe) return and let the call proceed."""
    try:
        import forge_heartbeat
        gap = _probe_sec()
        key = _req_key(req)
        fp = forge_heartbeat._ai_fp(key)
        h = forge_heartbeat.ai_health()
        now = time.time()
        down = fp in (h.get("hardBy") or {})
        with _PROBE_LOCK:
            wait = gap - (now - _PROBE_AT.get(fp, 0))
            # Stamp EVERY call we let through: a failure then starts the quiet window at once,
            # and while down, a pass-through is the probe.
            if gap <= 0 or not down or wait <= 0:
                _PROBE_AT[fp] = now
                return
        why = (h.get("lastError") or h.get("reason") or "Anthropic credit balance exhausted")
    except Exception:  # noqa: BLE001
        return
    msg = (f"{_CIRCUIT_MARK} {why} — AI paused, next probe in {int(wait)}s "
           "(top up credits / replace the key)")
    body = json.dumps({"error": {"type": "circuit_open", "message": msg}}).encode()
    import io
    raise AICircuitOpen(req.full_url, 400, msg, {}, io.BytesIO(body))


def _enforce_model(req):
    """The allowlist. Rewrites a banned model in the outgoing body to SMART_MODEL."""
    if not getattr(req, "data", None):
        return
    body = json.loads(req.data)
    safe = allowed_model(body.get("model"))
    if safe != body.get("model"):
        body["model"] = safe
        if "thinking" not in body:    # an old id got no thinking fields; don't run Sonnet at "high"
            body.update(thinking_params(safe, body.get("max_tokens", 1200)))
        req.data = json.dumps(body).encode()


def claude_urlopen(req, timeout):
    """urllib.request.urlopen(req) -> parsed JSON, with <=2 retries on transient failures.
    Re-raises the ORIGINAL exception (HTTPError body unread) so callers' except blocks
    read the real Anthropic message exactly as before. EVERY Anthropic request passes here
    (post_messages, agent_runner, marcus_engine): test_model_policy checks it stays that way."""
    if paid_ai_off():   # fail fast, no network: same error shape as an open circuit
        import io
        msg = f"{_CIRCUIT_MARK} paid AI off (FORGE_PAID_AI=0) — Grok bots do this work now"
        body = json.dumps({"error": {"type": "circuit_open", "message": msg}}).encode()
        raise AICircuitOpen(req.full_url, 400, msg, {}, io.BytesIO(body))
    _enforce_model(req)
    _circuit_gate(req)
    for wait in (*_RETRY_BACKOFF, None):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if wait is None or e.code not in _RETRY_CODES:
                raise
            try:
                e.close()
            except Exception:  # noqa: BLE001
                pass
        except OSError as e:   # URLError / connection reset — fast failures only
            # A timeout already burned the full `timeout`; retrying would triple the time a
            # chat handler thread blocks (Codex review). Re-raise direct + wrapped timeouts.
            timed_out = isinstance(e, (TimeoutError, socket.timeout)) or isinstance(
                getattr(e, "reason", None), (TimeoutError, socket.timeout))
            if wait is None or timed_out:
                raise
        time.sleep(wait)


def post_messages(key, payload):
    """One Messages API call with the shared plumbing: transient retries, the real
    error text on an HTTP error, the AI-health stamp and cost telemetry. Returns the
    raw response dict — the tool-use loops (telegram_agent) need content blocks."""
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps(payload).encode(),
        headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
        method="POST",
    )
    try:
        data = claude_urlopen(req, call_timeout(payload["max_tokens"]))   # <=2 transient retries
    except urllib.error.HTTPError as e:
        # urllib's default str(e) is just "HTTP Error 400: Bad Request" — the
        # real reason (low credit balance, rate limit, bad model) lives in the
        # JSON body, which urllib discards. Read it so every agent's "reaching
        # my brain" message shows the actual cause instead of an opaque code.
        try:
            body = json.loads(e.read().decode())
            msg = (body.get("error") or {}).get("message") or str(e)
        except Exception:  # noqa: BLE001
            msg = str(e)
        _ai_health(False, e.code, msg, key)
        err = RuntimeError(f"Anthropic API error ({e.code}): {msg}")
        err.code = e.code      # transient_error() reads it: the chat router falls back on a 5xx
        raise err from None
    except Exception as e:  # noqa: BLE001 — network / timeout: transient, then re-raise
        _ai_health(False, None, e, key)
        raise
    _ai_health(True, key=key)
    try:  # cost telemetry — best-effort, never blocks the call
        import cost_tracker
        u = data.get("usage") or {}
        cost_tracker.record_anthropic(
            data.get("model") or payload.get("model") or MODEL, u.get("input_tokens"), u.get("output_tokens"),
            cache_write_tokens=u.get("cache_creation_input_tokens"),
            cache_read_tokens=u.get("cache_read_input_tokens"))
    except Exception:
        pass
    return data


def _claude(key, system, user, max_tokens=1200, tools=None, model=None, effort="low"):
    messages = [{"role": "user", "content": user}]
    use_model = model or MODEL
    # System prompts here are mostly static (creed/playbook/brief text reloaded from
    # disk) and get resent on nearly every call within a session — cache_control lets
    # Anthropic skip re-processing the unchanged prefix (~90% cheaper on a hit).
    # Below the per-model minimum this is silently a no-op, so always safe to send.
    if isinstance(system, str) and len(system) >= _CACHE_MIN_CHARS:
        system_payload = [{"type": "text", "text": system,
                            "cache_control": {"type": "ephemeral"}}]
    else:
        system_payload = system
    payload = {
        "model": use_model,
        "system": system_payload,
        "messages": messages,
        **thinking_params(use_model, max_tokens, effort),
    }
    if tools:
        # e.g. [{"type": "web_search_20250305", "name": "web_search", "max_uses": 4}]
        payload["tools"] = tools
    continuations, widened = 0, False
    while True:
        data = post_messages(key, payload)
        if data.get("stop_reason") == "pause_turn" and continuations < 3:
            messages.append({"role": "assistant", "content": data["content"]})
            continuations += 1
            continue
        text = "".join(b.get("text", "") for b in data.get("content", [])).strip()
        if not text and data.get("stop_reason") == "max_tokens" and not widened:
            widened = True                 # thinking ate the whole cap: once more with room
            payload["max_tokens"] *= 2
            continue
        return text


# ── Chat router ───────────────────────────────────────────────────────────────
# Tool-loop chats (dash_live.ask, telegram_agent.chat, agent_runner) start on FAST and hand the
# turn to SMART when it needs more. The restart is from the ORIGINAL messages: thinking blocks
# don't cross models. Haiku's reads just rerun; only READ_TOOLS run on it (not a write, not a
# teammate consult, not any tool added later), so nothing with a side effect runs twice.
ESCALATED = object()
READ_TOOLS = frozenset(("api_get", "route_help", "find_people", "pipeboard_read", "mac_status"))
ESCALATE_TOOL = {
    "name": "escalate",
    "description": "Hand this whole request to the stronger model, which restarts it from the "
                   "owner's message. Call it FIRST, before any read, for: planning or a "
                   "recommendation (how should I, what should we do, cut, fix, prioritize), "
                   "anything written for another person (a text, an email, ad copy), a money "
                   "decision, or work that needs more than one lookup. Skip it only for one plain "
                   "lookup of a number, name, date or status. The owner never sees this call.",
    "input_schema": {"type": "object", "properties": {}},
}
ESCALATE_LINE = ("ROUTING: planning, recommendations, writing for anyone, money decisions and "
                 "multi-step work: call escalate first, before any read. Plain lookups stay here.")


def hinted(system, extra):
    """The system blocks for one turn: the cheap model, which is offered escalate, also gets the
    one routing line. The last model has no escalate (extra is empty) and gets nothing added."""
    return system + [{"type": "text", "text": ESCALATE_LINE}] if extra else system


def chat_models():
    """The models one chat turn may use, in order. FORGE_CHAT_ROUTER=0 sends chat straight to SMART."""
    if os.environ.get("FORGE_CHAT_ROUTER", "1") == "0" or FAST_MODEL == SMART_MODEL:
        return [SMART_MODEL]
    return [FAST_MODEL, SMART_MODEL]


def hand_up(uses, said, final):
    """Must this FAST response restart on SMART? Yes for escalate, for any tool outside READ_TOOLS
    (it never runs here), and for a final answer with no text (a refusal, or thinking ate the cap)."""
    return any(u.get("name") not in READ_TOOLS for u in uses) or (final and not said)


def transient_error(e):
    """Did the model call fail before it answered, in a way worth one try on the next model? Yes for
    a 5xx (529 overloaded included), a timeout or a dropped connection. No for a 4xx: bad request,
    auth, credit/billing, the circuit gate, a 429 rate limit - the next model would get the same."""
    code = getattr(e, "code", None)
    if isinstance(code, int):
        return code >= 500
    return isinstance(e, OSError)     # URLError, ConnectionError, TimeoutError, socket.timeout


def routed(turn, models=None, on_fallback=None):
    """turn(model, extra_tools) -> its result, or ESCALATED to restart on the next model. The last
    model is offered no escalate, so a turn restarts at most once. A transient API failure on a
    non-last model restarts the same way (on_fallback("haiku_error") first, for receipts). That is
    safe after tool calls: only READ_TOOLS ever run on a non-last model (hand_up), so a restart
    reruns reads and nothing with a side effect. The last model's failure just raises: no second fallback."""
    models = models or chat_models()
    for model in models[:-1]:
        try:
            out = turn(model, [ESCALATE_TOOL])
        except Exception as e:  # noqa: BLE001
            if not transient_error(e):
                raise
            if on_fallback:
                on_fallback("haiku_error")
            continue
        if out is not ESCALATED:
            return out
    return turn(models[-1], [])


# The parallel analyst panel — each gets the full metrics, focuses on one lens.
ANALYSTS = [
    ("response", "response speed & coverage — unanswered seller texts, reply rate, "
     "median reply latency, and the cost of slow replies in wholesale"),
    ("messaging", "message & objection quality — the classification mix (READY/PRICE/"
     "NRN/HELP/DNC), what sellers are actually saying, and what's converting vs stalling"),
    ("markets", "per-market performance — which market tags produce engaged sellers vs "
     "dead volume, and where to concentrate or cut spend"),
    ("conversion", "conversion — how conversations turn into opportunities & pipeline value, "
     "and the biggest leak between reply and deal"),
    ("marcus", "Marcus reply quality — based on his sent/suppressed/dismissed counts and "
     "classification handling, how his drafting should improve"),
]


def _analyst(key, lens_key, lens_desc, metrics):
    system = (
        "You are a sharp real-estate wholesaling analyst reviewing a week of "
        "GoHighLevel SMS data for an operator (Yahjair). Be specific and numeric. "
        f"Focus ONLY on: {lens_desc}. "
        "Return STRICT JSON: {\"findings\":[\"...\"],\"recommendations\":[\"...\"],"
        "\"playbook_notes\":[\"concrete reply guidance Marcus should follow\"]}. "
        "3-5 items each, no prose outside JSON."
    )
    user = f"METRICS:\n{json.dumps(metrics, indent=2)}\n\nReturn the JSON now."
    try:
        txt = _claude(key, system, user, max_tokens=900, model=SMART_MODEL, effort="low")
        s, e = txt.find("{"), txt.rfind("}")
        if s < 0 or e <= s:
            raise ValueError("no JSON object in analyst response")
        return {"lens": lens_key, **json.loads(txt[s:e + 1])}
    except Exception as ex:  # noqa: BLE001
        return {"lens": lens_key, "findings": [], "recommendations": [],
                "playbook_notes": [], "error": str(ex)}


def _synthesize(key, metrics, analysts):
    system = (
        "You are the Chief of Staff synthesizing analyst reports into one weekly "
        "review for a real-estate wholesaler. Output GitHub-flavored markdown with "
        "these sections: '## TL;DR' (3 bullets), '## What's working', '## What to fix "
        "this week' (ranked, specific, numeric), '## Marcus playbook' (concrete SMS "
        "reply rules: tone, objection handling, what to say for READY/PRICE/NRN/HELP). "
        "Be direct and tactical. No fluff."
    )
    user = ("WEEK METRICS:\n" + json.dumps(metrics, indent=2)
            + "\n\nANALYST REPORTS:\n" + json.dumps(analysts, indent=2)
            + "\n\nWrite the markdown review now.")
    try:
        import agent_coach
        user += agent_coach.insights_block("marcus", "wholesale")
    except Exception:
        pass
    return _claude(key, system, user, max_tokens=2000, effort="medium", model=SMART_MODEL)


def _extract_playbook(report_md):
    """Pull the '## Marcus playbook' section out of the synthesized report."""
    marker = "## Marcus playbook"
    i = report_md.find(marker)
    if i < 0:
        return ""
    return report_md[i + len(marker):].strip()


def latest():
    if LATEST_FILE.exists():
        try:
            return json.loads(LATEST_FILE.read_text())
        except Exception:
            pass
    return {"hasReview": False, "needsKey": _api_key() is None}


def run(get_metrics):
    """get_metrics() -> the analytics bundle. Returns a summary dict for the UI."""
    key = _api_key()
    if not key:
        return {"needsKey": True,
                "message": "Add ANTHROPIC_API_KEY to ghl.env to enable the weekly review."}
    started = time.time()
    metrics = get_metrics()

    # Fan out the analyst panel in parallel.
    with ThreadPoolExecutor(max_workers=5) as ex:
        reports = list(ex.map(
            lambda a: _analyst(key, a[0], a[1], metrics), ANALYSTS))

    try:
        report_md = _synthesize(key, metrics, reports)
    except Exception as e:  # noqa: BLE001 — surface the real reason (e.g. credits), not a bare 500
        return {"hasReview": False, "needsKey": False, "error": str(e)[:300]}
    playbook = _extract_playbook(report_md)

    date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    # Write the full report into the brain Log.
    log_rel = f"Log/forge-review-{date}.md"
    log_md = (f"---\ntype: review\nsource: forge-rei-os\ndate: {date}\n---\n\n"
              f"# FORGE Weekly Review — {date}\n\n_Generated {stamp} from "
              f"{metrics.get('scope', 0)} conversations._\n\n{report_md}\n")
    w1 = brain_io.write_note(log_rel, log_md, reason=f"weekly review {date}")

    # Maintain the living Marcus playbook (closes the learning loop).
    pb_md = (f"---\ntype: skill\nname: marcus-playbook\nupdated: {date}\n---\n\n"
             f"# Marcus Playbook\n\n_Auto-maintained by the FORGE weekly review "
             f"({stamp}). Marcus loads this into his reply-draft prompt._\n\n"
             f"{playbook or 'No playbook guidance this week.'}\n")
    w2 = brain_io.write_note("Skills/marcus-playbook.md", pb_md,
                             reason=f"update Marcus playbook {date}")

    summary = {
        "hasReview": True,
        "date": date,
        "stamp": stamp,
        "scope": metrics.get("scope", 0),
        "report": report_md,
        "logPath": log_rel,
        "playbookPath": "Skills/marcus-playbook.md",
        "committed": w1.get("committed") or w2.get("committed"),
        "analysts": [{"lens": r["lens"], "findings": len(r.get("findings", [])),
                      "error": r.get("error")} for r in reports],
        "elapsedSec": round(time.time() - started, 1),
        "needsKey": False,
    }
    forge_atomic.atomic_write_json(LATEST_FILE, summary)
    return summary


if __name__ == "__main__":
    # Standalone weekly run (used by the LaunchAgent): hit the live connector for metrics.
    import urllib.request as _u
    def _metrics():
        with _u.urlopen("http://localhost:7799/api/analytics?days=7", timeout=120) as r:
            return json.loads(r.read().decode())
    print(json.dumps(run(_metrics), indent=2)[:500])
