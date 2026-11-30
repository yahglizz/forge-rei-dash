"""daycare_audit.py — the daily daycare audit: what the bots actually did, read from the stores they keep.

build(now) -> dict. Code only: no LLM call, no network, no GHL. It reads:
  marcus_state/daycare_replies.json       drafts: inboundAt, createdAt, status, edited, auto, closedAt, center/brand
  marcus_state/daycare_pipeline(_amt).json board cards: stageName, status, updatedAt, center
  daycare_llm.events() / last() / mode()   Grok transport (in memory: resets when the service restarts)
  grok_actions.conf_rows(since)            bot actions run vs asked-the-owner (optional; Unknown if absent)
Every metric carries `src`; a store that is missing gives "Unknown", never a guess. Output holds counts,
ages, opportunity ids and stage names only: no names, phones, emails or message text.
A Touch of Blessings sites and A Mother's Touch are kept apart.

flags: plain-English problems, worst first. Each has fix_tier (haiku | sonnet | opus | owner) and owner_tap,
so Orion (mission_control_agent.review_daycare) can hand the fix to the cheapest safe worker.

FORGE_DAYCARE_AUDIT=0 turns off the route and the Slack block. Persisted: marcus_state/daycare_audit.json.
"""
from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path

import forge_atomic

HERE = Path(__file__).resolve().parent
REPLIES = HERE / "marcus_state" / "daycare_replies.json"
PIPE = HERE / "marcus_state" / "daycare_pipeline.json"
PIPE_AMT = HERE / "marcus_state" / "daycare_pipeline_amt.json"
OUT = HERE / "marcus_state" / "daycare_audit.json"
TIERS = ("haiku", "sonnet", "opus", "owner")
U = "Unknown"
DAY = 86400
STUCK_DAYS = float(os.environ.get("FORGE_AUDIT_STUCK_DAYS") or 7)
WAIT_FLAG_SEC = 2 * 3600          # a draft waiting on the owner longer than this is a flag
SLOW_P90_SEC = 600                # parent text -> draft ready, p90 over 10 min is a flag
CLOSED_STAGES = {"enrolled", "lost", "closed", "closed lost", "withdrawn", "not interested"}


def enabled():
    return os.environ.get("FORGE_DAYCARE_AUDIT", "1") != "0"


def _read(path):
    try:
        d = json.loads(Path(path).read_text())
        return d if isinstance(d, dict) else None
    except Exception:  # noqa: BLE001 - missing or corrupt store = Unknown
        return None


def _stats(secs):
    if not secs:
        return {"n": 0, "median": None, "p90": None}
    s = sorted(secs)
    mid = len(s) // 2
    med = s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2
    return {"n": len(s), "median": round(med), "p90": round(s[max(0, math.ceil(0.9 * len(s)) - 1)])}


def _scope(d):
    """'amt' for A Mother's Touch, else the ATOB center label, else 'atob-unsited'."""
    if "mother" in str(d.get("brand") or "").lower():
        return "amt"
    return str(d.get("center") or "").strip() or "atob-unsited"


# ── replies desk ──────────────────────────────────────────────────────────────
def _replies(now):
    st = _read(REPLIES)
    if st is None:
        return {"src": str(REPLIES.name), "value": U}
    drafts = [d for d in (st.get("drafts") or {}).values() if isinstance(d, dict)]
    ms = now * 1000

    def speed(window):
        by = {}
        for d in drafts:
            i, c = d.get("inboundAt"), d.get("createdAt")
            if i and c and c >= i and ms - i <= window * 1000:
                by.setdefault(_scope(d), []).append((c - i) / 1000)
        allv = [v for vs in by.values() for v in vs]
        return {"all": _stats(allv), "byScope": {k: _stats(v) for k, v in sorted(by.items())}}

    pending = [d for d in drafts if d.get("status") == "pending"]
    waiting = {}
    for d in pending:
        w = waiting.setdefault(_scope(d), {"count": 0, "oldestSec": 0})
        w["count"] += 1
        w["oldestSec"] = max(w["oldestSec"], int((ms - (d.get("createdAt") or ms)) / 1000))
    decided = {}
    for d in drafts:
        if not d.get("closedAt") or ms - d["closedAt"] > DAY * 1000:
            continue
        s = d.get("status")
        k = ("auto" if d.get("auto") else "edited" if d.get("edited") else "approved") if s == "sent" else \
            "rejected" if s == "dismissed" else None
        if k:
            sc = decided.setdefault(_scope(d), {"approved": 0, "edited": 0, "rejected": 0, "auto": 0})
            sc[k] += 1
    return {"src": str(REPLIES.name), "lastRunAt": st.get("lastRunAt"),
            "speed24h": speed(DAY), "speed7d": speed(7 * DAY),
            "awaiting": {"count": len(pending),
                         "oldestSec": max((w["oldestSec"] for w in waiting.values()), default=0),
                         "byScope": waiting},
            "owner24h": decided}


# ── pipeline (stuck families) ─────────────────────────────────────────────────
def _stuck(now, path, board):
    st = _read(path)
    if st is None or not st.get("fetchedAt"):
        return {"src": str(Path(path).name), "value": U, "board": board}
    rows = []
    for c in st.get("cards") or []:
        stage = str(c.get("stageName") or "").strip()
        if str(c.get("status") or "open").lower() not in ("open", "") or stage.lower() in CLOSED_STAGES:
            continue
        upd = c.get("updatedAt") or 0
        days = (now * 1000 - upd) / (DAY * 1000) if upd else None
        if days is not None and days > STUCK_DAYS:
            rows.append({"id": c.get("opportunityId"), "stage": stage, "days": round(days, 1),
                         "site": "amt" if board == "amt" else (c.get("center") or "atob-unsited")})
    rows.sort(key=lambda r: -r["days"])
    return {"src": str(Path(path).name) + " (GHL updatedAt, a proxy for the last stage change)",
            "board": board, "fetchedAt": st.get("fetchedAt"), "overDays": STUCK_DAYS,
            "count": len(rows), "families": rows[:25]}


# ── Grok transport ────────────────────────────────────────────────────────────
def _grok(now):
    try:
        import daycare_llm
    except Exception:  # noqa: BLE001
        return {"src": "daycare_llm", "value": U}
    ev = [e for e in daycare_llm.events() if e.get("t", 0) > now - DAY]
    fb = [e for e in ev if e.get("kind") == "fallback"]
    out = [e for e in fb if str(e.get("reason", "")).startswith("NoFallback")]
    bots = {b: {"ok": v.get("ok"), "ageSec": int(now - v.get("t", now)),
                "loggedOut": "LoggedOut" in str(v.get("err") or ""),
                "leakBlocked": "contact data" in str(v.get("err") or "")}
            for b, v in daycare_llm.last().items()}
    return {"src": "daycare_llm.events()/last() (in memory since the last restart)",
            "mode": daycare_llm.mode(), "fallbacks24h": len(fb) - len(out), "outages24h": len(out),
            "shadowErrors24h": sum(1 for e in ev if e.get("kind") == "shadow_error"),
            "loggedOut": any("LoggedOut" in str(e.get("reason")) for e in out) or any(
                b["loggedOut"] and b["ok"] is False for b in bots.values()),
            "leakBlocked": any("contact data" in str(e.get("reason")) for e in ev) or any(
                b["leakBlocked"] for b in bots.values()),
            "bots": bots}


# ── bot actions: run vs asked the owner ──────────────────────────────────────
def _actions(now):
    try:
        import grok_actions
        rows = list(grok_actions.conf_rows(now - DAY))    # written by another lane; shape not guaranteed
    except Exception:  # noqa: BLE001 - module/function/file not there yet
        return {"src": "grok_actions.conf_rows", "value": U}
    ran = sum(1 for r in rows if r.get("ran") is True)          # row: {t, do, conf, source, ran, asked, reason}
    asked = sum(1 for r in rows if r.get("asked") is True)
    return {"src": "grok_actions.conf_rows (grok_conf_log.jsonl)", "rows": len(rows), "ran": ran,
            "askedOwner": asked, "neither": len(rows) - sum(1 for r in rows if r.get("ran") or r.get("asked"))}


# ── flags ─────────────────────────────────────────────────────────────────────
def _flag(fid, sev, text, tier, owner_tap=False, scope="all"):
    assert tier in TIERS
    return {"id": fid, "sev": sev, "text": text, "fix_tier": tier, "owner_tap": owner_tap, "scope": scope}


def _flags(a, now):
    f = []
    g, r = a["grok"], a["replies"]
    if g.get("value") != U:
        if g["leakBlocked"]:
            f.append(_flag("grok_leak", 95, "Grok returned contact data that was not in the request (blocked). "
                           "Another family may be leaking into a bot thread.", "opus"))
        if g["outages24h"] or any(b["ok"] is False for b in g["bots"].values()):
            if g["loggedOut"]:
                f.append(_flag("grok_logged_out", 90, "A Grok bot is logged out. Drafting is paused until you "
                               "sign it back in.", "owner", True))
            else:
                f.append(_flag("grok_down", 85, f"Grok failed {g['outages24h']} time(s) in 24h or a bot's last ask "
                               "failed. Reload the browser-harness daemons and re-check.", "haiku"))
        if g["fallbacks24h"]:
            f.append(_flag("claude_fallback", 50, f"{g['fallbacks24h']} draft(s) fell back to Claude. Claude "
                           "should never be the fallback; check FORGE_DAYCARE_FALLBACK=none.", "haiku"))
    if r.get("value") == U:
        f.append(_flag("replies_store", 40, "Reply desk store is missing; speed and approvals are Unknown.", "haiku"))
    else:
        w = r["awaiting"]
        if w["count"] and w["oldestSec"] > WAIT_FLAG_SEC:
            f.append(_flag("drafts_waiting", 80, f"{w['count']} parent draft(s) wait for your tap; the oldest is "
                           f"{w['oldestSec'] // 3600} h old.", "owner", True))
        p90 = r["speed24h"]["all"]["p90"]
        if p90 is not None and p90 > SLOW_P90_SEC:
            f.append(_flag("slow_drafts", 60, f"Drafts are slow: p90 {p90 // 60} min from parent text to draft "
                           "ready (target under 10). Root cause unknown; check logs first, escalate if unclear.", "haiku"))
        tot = {k: sum(s[k] for s in r["owner24h"].values()) for k in ("approved", "edited", "rejected")}
        n = sum(tot.values())
        if n >= 4 and (tot["edited"] + tot["rejected"]) / n >= 0.5:
            f.append(_flag("draft_quality", 55, f"You edited or rejected {tot['edited'] + tot['rejected']} of {n} "
                           "drafts in 24h. Tune the Parents bot prompt source.", "sonnet"))
        if not r.get("lastRunAt") or now * 1000 - r["lastRunAt"] > DAY * 1000:
            f.append(_flag("replies_idle", 70, "Reply desk has not swept in 24h. Re-run the Replies loop.", "haiku"))
    for key, scope in (("stuckAtob", "atob"), ("stuckAmt", "amt")):
        s = a[key]
        if s.get("value") == U:
            f.append(_flag(f"{key}_unread", 30, f"{'AMT' if scope == 'amt' else 'ATOB'} board never read; stuck "
                           "families Unknown. Re-run the pipeline refresh.", "haiku", scope=scope))
        elif s["count"]:
            f.append(_flag(key, 65, f"{s['count']} {'AMT' if scope == 'amt' else 'ATOB'} famil"
                           f"{'y' if s['count'] == 1 else 'ies'} sat in one stage over {s['overDays']:g} days. "
                           "Decide: move, nudge or mark Lost.", "owner", True, scope))
    f.sort(key=lambda x: -x["sev"])
    return f


def build(now=None):
    now = now or time.time()
    a = {"ok": True, "at": int(now * 1000), "window": "24h (speed also 7d)",
         "replies": _replies(now), "stuckAtob": _stuck(now, PIPE, "enrollment"),
         "stuckAmt": _stuck(now, PIPE_AMT, "amt"), "grok": _grok(now), "botActions": _actions(now)}
    a["flags"] = _flags(a, now)
    return a


# ── persistence + route ───────────────────────────────────────────────────────
def save(audit, review):
    try:
        forge_atomic.atomic_write_json(forge_atomic.guard_state_path(OUT),
                                       {"at": audit.get("at"), "audit": audit, "review": review})
    except Exception:  # noqa: BLE001 - a log write never fails the audit
        pass


def latest():
    return _read(forge_atomic.guard_state_path(OUT)) or {}


def api(q=None):
    """GET /api/daycare/audit[?polish=1]. Fresh audit + Orion's review. polish=1 asks the Grok owner bot to
    reword the verdict (never Claude); without it the review is code only."""
    if not enabled():
        return {"ok": True, "enabled": False}
    import mission_control_agent
    q = q or {}
    polish = str((q.get("polish") or [""])[0]) == "1"
    audit = build()
    review = mission_control_agent.review_daycare(audit, polish=polish)
    save(audit, review)
    return {"ok": True, "enabled": True, "audit": audit, "review": review}
