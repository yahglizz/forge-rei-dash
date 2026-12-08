"""daycare_leads.py — Solomon · Leads: the Daycare Lead Desk, Solomon's enrollment-lead lane
(read-only enrollment-lead visibility).

Solomon (daycare_director) is the daycare's ONE agent; this loop is one of his lanes, not a
separate identity. Its owner alerts and bus notes go out as Solomon, its heartbeat label is
"Solomon · Leads" (the loop key stays `daycare_leads`), and its state feeds his brief
(`leadDesk`) and his Agent Control Center row.

Why: the 2026-09-12 re-engagement audit found the enrollment leak is human follow-through,
not capture — website leads land in GHL and get one templated text, then tours, call-backs
and replies get dropped. Nothing on the box watched them. This loop does.

What it does, every 15 min on the box (FORGE_MARCUS gate lives in connector.main):
  1. Pages the daycare GHL location's contacts (daycare_ghl.iter_contacts) and keeps the
     new-inquiry leads (`form-type-new-inquiry` / `website-lead`, written by the brand-kit
     website/api/enroll.js), plus untagged webchat/phone contacts nobody has answered yet.
  2. Reads each lead's conversation messages + GHL tasks and derives, with the pure
     `derive()` below: stage NEW → CONTACTED → RESPONDED, or NEEDS_HUMAN with reasons;
     source (`source-*`), center (`loc-*`), first-response time (auto) and first human
     reply, open/overdue call task.
  3. Saves marcus_state/daycare_leads.json; `view()` serves /api/daycare/leads, `kpis()`
     the dashboard numbers, `needs_human()` the Owner Actions list.
  4. When a lead NEWLY needs a human, posts ONE owner alert (agent_bus + Telegram), deduped
     per lead+reason episode, only 8am–9pm ET. The bus copy carries the contact id + reason
     codes only (skill_forge samples bus text to disk); the parent's first name rides only
     the direct Telegram line to the owner's phone.

Hard limits (CLAUDE.md rule 2 + the daycare creed): ZERO Claude calls, sends NOTHING to
families, writes NOTHING to GHL (GET only), claims NO facts (no availability, price or
licensing text). The only writes are its own state file and the owner alert. Logs carry
ids + counts only — never a family's name, phone or message text. Message bodies are read
only to spot an opt-out ("STOP") and are never stored.

Stdlib only.
"""
from __future__ import annotations

import html
import json
import os
import statistics
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import daycare_ghl
import forge_atomic
import forge_heartbeat
import forge_ops
import seller_classify

HERE = Path(__file__).resolve().parent
STATE = HERE / "marcus_state" / "daycare_leads.json"
_LOCK = threading.Lock()

INTERVAL = int(os.environ.get("FORGE_DAYCARE_LEADS_INTERVAL", "900"))   # 15 min
ET = ZoneInfo("America/New_York")
OPEN_HOUR, CLOSE_HOUR = 8, 21          # 8am–9pm ET — same window enroll.js texts in
UNANSWERED_SEC = 15 * 60               # business-hours seconds before a reply is overdue
LOOKBACK_DAYS = 90                     # form leads quiet longer than this leave the desk
CHAT_DAYS = 30                         # untagged chat/phone contacts: recent only
ALERT_KEEP_DAYS = 120                  # prune old alert-dedupe keys
CONV_LOOKUPS = 50                      # per-sweep GETs for leads outside the 100-thread window
CONTACT_PAGES, PAGE_SIZE = 6, 100      # iter_contacts cap; a full cap = maybe truncated

LEAD_TAGS = {"form-type-new-inquiry", "website-lead"}
# Existing families (Family Contact Form, one-tap enroll, dashboard sync) — never leads.
FAMILY_TAGS = {"daycare family", "family-contact-form", "form-type-existing-family",
               "enrolled", "existing-student"}
QUEUED_TAG = "speed-to-lead-queued"    # enroll.js: overnight text held for the 8am flush
PREF_CALL_TAG = "pref-call-30"         # enroll.js: "call me in the next 30 minutes"
# Custom-field ids from enroll.js GHL_FIELD (plain identifiers, not secrets).
CF_PARENT_FIRST = "N3T1MeOASolGi2rJbqb6"   # smsParentFirst — parent_first_name merge field
CF_STL_SENT = "jIvSMjidWtTzVwD6kbw3"       # speedToLeadSent — contact.speed_to_lead_sent
# ASSUMPTION (GHL message `source`): these mark automated sends (the speed-to-lead
# workflow, campaigns, bulk sends). Any other outbound — including one with no source —
# counts as a human reply, which errs toward FEWER false "needs human" alarms.
AUTO_SOURCES = {"workflow", "campaign", "bulk_actions", "automation"}

CENTER_LABEL = {
    "loc-921-n-18th": "921 N 18th St",
    "loc-2318-cecil-b-moore": "2318 Cecil B Moore",
    "loc-1923-cecil-b-moore": "1923 Cecil B Moore (AMT)",
}
# code -> (owner-facing reason, title verb, Owner Actions priority). Order = priority.
REASONS = {
    "pref_call": ("Asked for a call within 30 min — no reply logged yet", "Call", "URGENT"),
    "unanswered": ("Parent message unanswered 15+ min (business hours)", "Reply to", "URGENT"),
    "overdue_task": ("GHL call task is overdue", "Call", "REVENUE"),
    "sms_queued": ("Auto-text queued overnight — not sent yet", "Check on", "NORMAL"),
}
_PRIORITY_RANK = {"URGENT": 0, "REVENUE": 1, "CUSTOMER": 2, "NORMAL": 3}

# ── W2-5 pipeline stages (tours / applications / enrollments) ─────────────────
# Three sources, all internal: GHL tags (already fetched — no new GET), the contact→child
# ledger (daycare_ghl, a Supabase child row exists = ENROLLED), and the owner's one-tap
# LOCAL mark (marcus_state/daycare_lead_stages.json — never written to GHL, never messages
# a family). PRECEDENCE: the furthest stage across all sources wins, rank order below
# (ENROLLED > LOST > APPLICATION > TOUR_COMPLETED > TOUR_BOOKED); a tie credits the
# stronger source (ledger > ghl_tag > local). So a local mark can ADVANCE a lead or reopen
# a locally-lost one, but never hides GHL/ledger evidence; clearing the mark reverts. No
# pipeline signal → the flow stage (NEW/CONTACTED/RESPONDED/NEEDS_HUMAN) shows. ENROLLED
# and LOST are CLOSED: their reasons drop, so they leave needs-human, Owner Actions and
# alerts. Open pipeline stages keep their reasons (a toured parent can still be unanswered).
PIPELINE = ("TOUR_BOOKED", "TOUR_COMPLETED", "APPLICATION", "LOST", "ENROLLED")
_STAGE_RANK = {s: i for i, s in enumerate(PIPELINE)}
CLOSED = {"ENROLLED", "LOST"}
STAGES_STATE = HERE / "marcus_state" / "daycare_lead_stages.json"
_STAGES_LOCK = threading.Lock()


def _norm_tag(t):
    return "-".join(str(t).strip().lower().replace("_", " ").split())


# ASSUMPTION: the daycare GHL has no stage-tag convention yet — these are the obvious
# spellings (normalized: lowercase, spaces/underscores -> "-"). The family tags already
# mean "enrolled family" (collect() treats them so), so they count as ENROLLED.
STAGE_TAGS = {
    "tour-booked": "TOUR_BOOKED", "tour-scheduled": "TOUR_BOOKED",
    "tour-completed": "TOUR_COMPLETED", "tour-done": "TOUR_COMPLETED", "toured": "TOUR_COMPLETED",
    "application": "APPLICATION", "application-submitted": "APPLICATION", "applied": "APPLICATION",
    "lost": "LOST", "closed-lost": "LOST", "not-interested": "LOST",
    **{_norm_tag(t): "ENROLLED" for t in FAMILY_TAGS},
}


def tag_stage(tags):
    """Furthest pipeline stage named by a contact's GHL tags, else None."""
    hits = [STAGE_TAGS[n] for n in map(_norm_tag, tags or ()) if n in STAGE_TAGS]
    return max(hits, key=_STAGE_RANK.get) if hits else None


# ── pure helpers ──────────────────────────────────────────────────────────────
def _sec(v):
    """GHL timestamp (epoch s/ms number or digit string, or ISO-8601) -> epoch seconds."""
    if v in (None, ""):
        return None
    try:
        if isinstance(v, (int, float)) or str(v).strip().isdigit():
            n = float(v)
            return n / 1000 if n > 1e11 else n
        dt = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
    except (TypeError, ValueError):
        return None


def _ms(s):
    return int(s * 1000) if s is not None else None


def _tags(contact):
    return {str(t).strip().lower() for t in (contact.get("tags") or [])}


def _is_amt(tags):
    """A Mother's Touch (1923 Cecil B. Moore) is a separate legal entity: `entity-amt` or a 1923
    `loc-` tag. Used only to keep AMT leads away from the A Touch of Blessings Grok bots."""
    return "entity-amt" in tags or any(t.startswith("loc-") and "1923" in t for t in tags)


def in_hours(now):
    """True inside 8am–9pm America/New_York."""
    return OPEN_HOUR <= datetime.fromtimestamp(now, ET).hour < CLOSE_HOUR


def business_secs(start, end):
    """Seconds of [start, end) that fall inside 8am–9pm ET (DST-correct: zoneinfo
    recomputes the offset for each day's wall-clock open/close)."""
    total = 0.0
    day = datetime.fromtimestamp(start, ET).replace(hour=0, minute=0, second=0, microsecond=0)
    while day.timestamp() < end:
        lo = max(start, day.replace(hour=OPEN_HOUR).timestamp())
        hi = min(end, day.replace(hour=CLOSE_HOUR).timestamp())
        total += max(0.0, hi - lo)
        day += timedelta(days=1)
    return total


def _events(messages):
    """Normalize GHL messages -> sorted [(t, direction, human, TYPE, body)].

    Activity rows are skipped. A picked-up inbound call (ASSUMPTION: meta.call.status or
    status == "completed") is itself the human reply, so it also yields a human outbound.
    """
    ev = []
    for m in messages or []:
        t = _sec(m.get("dateAdded") or m.get("date"))
        d = m.get("direction")
        mtype = str(m.get("messageType") or m.get("type") or "").upper()
        if t is None or d not in ("inbound", "outbound") or "ACTIVITY" in mtype:
            continue
        auto = str(m.get("source") or "").lower() in AUTO_SOURCES
        ev.append((t, d, d == "outbound" and not auto, mtype, m.get("body") or ""))
        call = (m.get("meta") or {}).get("call") or {}
        if d == "inbound" and "CALL" in mtype and (call.get("status") or m.get("status")) == "completed":
            ev.append((t, "outbound", True, mtype, ""))
    ev.sort(key=lambda e: e[0])   # stable: an inbound stays before its synthetic reply
    return ev


def _reason(code, since, anchor=""):
    return {"code": code, "text": REASONS[code][0], "since": _ms(since), "anchor": str(anchor)}


def derive(contact, messages, tasks, now, kind="form"):
    """Pure: one lead's desk row from its raw GHL contact + messages + tasks at `now`
    (epoch seconds). No I/O. Timestamps out are epoch ms; durations are seconds.
    messages=None means the thread could not be read (history unknown): reasons that
    hinge on "no reply seen" are withheld — missing data never pages the owner."""
    known = messages is not None
    tags = _tags(contact)
    cf = daycare_ghl._cf_map(contact)
    cid = str(contact.get("id") or "")
    ev = _events(messages)
    created = _sec(contact.get("dateAdded") or contact.get("createdAt")) or (ev[0][0] if ev else now)
    outs = [e[0] for e in ev if e[1] == "outbound"]
    ins = [e for e in ev if e[1] == "inbound"]
    humans = [e[0] for e in ev if e[2]]
    marker = _sec(cf.get(CF_STL_SENT))
    queued = QUEUED_TAG in tags
    # First response: the first outbound we can see; else the speed-to-lead marker (the
    # workflow sends ~3 min after it) — unless the text is still queued overnight.
    first_resp = outs[0] if outs else (marker if marker and not queued else None)
    tasks = [t for t in (tasks or []) if isinstance(t, dict)]
    open_tasks = sorted(((_sec(t.get("dueDate")), t) for t in tasks if not t.get("completed")
                         and _sec(t.get("dueDate")) is not None), key=lambda x: x[0])
    done_task = any(t.get("completed") for t in tasks)
    last_in = ins[-1] if ins else None
    opted_out = bool(last_in and seller_classify.is_opt_out(last_in[4]))

    reasons = []
    if known and PREF_CALL_TAG in tags and not humans and not done_task:
        reasons.append(_reason("pref_call", created))
    if (last_in and not opted_out and not any(h >= last_in[0] for h in humans)
            and business_secs(last_in[0], now) >= UNANSWERED_SEC):
        reasons.append(_reason("unanswered", last_in[0], anchor=_ms(last_in[0])))
    overdue = [(d, t) for d, t in open_tasks if d < now]
    if overdue:
        reasons.append(_reason("overdue_task", overdue[0][0], anchor=overdue[0][1].get("id") or ""))
    if known and queued and not outs:
        reasons.append(_reason("sms_queued", created))

    responded = bool(outs) and any(e[0] > outs[0] for e in ins)
    stage = ("NEEDS_HUMAN" if reasons else "RESPONDED" if responded
             else "CONTACTED" if (outs or marker) else "NEW")

    # GHL first_name is the CHILD (enroll.js); daycare_ghl resolves the parent from the
    # parent-name custom field, handling pre-2026-07-21 contacts too.
    fam = daycare_ghl._family_from_contact(contact)
    parent = _name(fam.get("parent_name")) or _name(cf.get(CF_PARENT_FIRST))
    loc = next((t for t in sorted(tags) if t.startswith("loc-")), "")
    src = next((t[len("source-"):] for t in sorted(tags) if t.startswith("source-")), "")
    location_id = contact.get("locationId") or ""
    return {
        "contactId": cid,
        "kind": kind,
        "parentName": parent,
        "childName": _name(fam.get("child_first")),   # display fallback when no parent name
        "center": CENTER_LABEL.get(loc) or loc or "Center unknown",
        "centerTag": loc,
        "source": src or (kind if kind != "form" else "unknown"),
        "createdAt": _ms(created),
        "stage": stage,
        "tagStage": tag_stage(tags),          # W2-5: GHL-tag pipeline stage (apply_stages)
        "reasons": reasons,
        "firstResponseSec": max(0, int(first_resp - created)) if first_resp is not None else None,
        "firstHumanSec": max(0, int(humans[0] - created)) if humans else None,
        "lastInboundAt": _ms(last_in[0]) if last_in else None,
        "lastOutboundAt": _ms(outs[-1]) if outs else None,
        "openTask": ({"dueAt": _ms(open_tasks[0][0]), "overdue": open_tasks[0][0] < now}
                     if open_tasks else None),
        "optedOut": opted_out,
        "historyKnown": known,
        "ghlUrl": (f"https://app.gohighlevel.com/v2/location/{location_id}/contacts/detail/{cid}"
                   if location_id and cid else ""),
        "locationId": location_id,            # Grok ping: ATOB GHL location check
        "amt": _is_amt(tags),                 # Grok ping: A Mother's Touch is never pinged
    }


def _chat_kind(messages):
    """'chat' / 'phone' for an untagged contact that reached us by webchat or call and
    that no human has answered yet; None otherwise (answered, or not a chat/call)."""
    ev = _events(messages)
    if any(e[2] for e in ev):
        return None
    types = [e[3] for e in ev if e[1] == "inbound"]
    if any("CHAT" in t for t in types):
        return "chat"
    if any("CALL" in t or "VOICEMAIL" in t for t in types):
        return "phone"
    return None


def load_marks():
    """The owner's local stage marks: {contactId: {"stage", "at"(ms)}}."""
    try:
        m = json.loads(STAGES_STATE.read_text()).get("marks")
        return m if isinstance(m, dict) else {}
    except Exception:  # noqa: BLE001 — missing/corrupt = no marks
        return {}


def apply_stages(leads, marks=None, children=None):
    """Overlay pipeline stages on desk rows (precedence: see PIPELINE above). Returns NEW
    dicts — saved state keeps the raw derive() rows. Idempotent. marks/children default to
    the local mark file and the contact→child ledger."""
    marks = load_marks() if marks is None else marks
    if children is None:
        try:
            children = daycare_ghl._load_form_children()
        except Exception:  # noqa: BLE001 — no ledger = no ledger evidence
            children = {}
    out = []
    for lead in leads or []:
        cid = lead.get("contactId") or ""
        local = (marks.get(cid) or {}).get("stage")
        row = dict(lead, flowStage=lead.get("flowStage") or lead.get("stage"), localStage=local)
        cands = [(s, src) for s, src in (("ENROLLED" if cid in children else None, "ledger"),
                                         (lead.get("tagStage"), "ghl_tag"), (local, "local"))
                 if s in _STAGE_RANK]
        if cands:
            s, src = max(cands, key=lambda c: _STAGE_RANK[c[0]])   # first max = stronger source
            row.update(stage=s, stageSource=src)
            if s in CLOSED:
                row["reasons"] = []
        else:
            row.update(stage=row["flowStage"], stageSource="flow")
        out.append(row)
    return out


def set_stage(contact_id, stage):
    """POST /api/daycare/leads/stage — the owner's one-tap LOCAL mark. Internal +
    reversible (stage empty/None clears it). Never touches GHL, never messages anyone."""
    cid = str(contact_id or "").strip()
    stage = str(stage or "").strip().upper() or None
    if not cid or len(cid) > 64:
        return {"ok": False, "error": "contact_id required"}
    if stage and stage not in _STAGE_RANK:
        return {"ok": False, "error": "stage must be one of " + ", ".join(PIPELINE)}
    if cid not in {l.get("contactId") for l in _load().get("leads") or []}:
        return {"ok": False, "error": "not a Lead Desk lead"}
    with _STAGES_LOCK:
        marks = load_marks()
        if stage:
            marks[cid] = {"stage": stage, "at": _ms(time.time())}
        else:
            marks.pop(cid, None)
        forge_atomic.atomic_write_json(STAGES_STATE, {"marks": marks})
    return {"ok": True, "contactId": cid, "stage": stage}


def kpis(leads=None, now=None):
    """New Leads 7d/30d (meta vs organic), median response times, needs-human count,
    pipeline counts. With no args, reads the saved desk (stages overlaid)."""
    if leads is None:
        leads = apply_stages(_load().get("leads") or [])
    now = now or time.time()

    def recent(days):
        return [l for l in leads if l.get("createdAt") and now - l["createdAt"] / 1000 <= days * 86400]

    def window(days):
        rows = recent(days)
        meta = sum(1 for l in rows if l.get("source") == "meta-ad")
        organic = sum(1 for l in rows if l.get("source") == "organic")
        return {"total": len(rows), "meta": meta, "organic": organic,
                "other": len(rows) - meta - organic}

    last30 = recent(30)
    auto = [l["firstResponseSec"] for l in last30 if l.get("firstResponseSec") is not None]
    human = [l["firstHumanSec"] for l in last30 if l.get("firstHumanSec") is not None]
    stages = {}
    for l in leads:
        stages[l.get("stage")] = stages.get(l.get("stage"), 0) + 1
    return {
        "newLeads7d": window(7),
        "newLeads30d": window(30),
        "medianResponseSec": int(statistics.median(auto)) if auto else None,
        "medianHumanResponseSec": int(statistics.median(human)) if human else None,
        "responseSample": len(auto),
        "humanSample": len(human),
        "needsHuman": sum(1 for l in leads if l.get("reasons") or l.get("stage") == "NEEDS_HUMAN"),
        "stages": stages,
        # W2-5: leads currently at each pipeline stage (desk window, 90d). Tags + marks are
        # optional, so a missing stage is indistinguishable from "not tracked": None
        # (Unknown, shown "—"), never a fake 0.
        "pipeline": {s: stages.get(s) or None for s in PIPELINE},
    }


def _name(v):
    """A usable display name, or "". A GHL custom field typed as one letter ("I") is junk,
    not a name — under 2 characters counts as missing."""
    v = str(v or "").strip()
    return v if len(v) >= 2 else ""


def display_name(lead, first_only=False):
    """Who a lead row is about, for owner-facing text: the parent's name → the child's
    ("Ava's family") → "New family". Guards rows saved before the 2-char rule too."""
    parent = _name(lead.get("parentName"))
    if parent:
        return (_name(parent.split(" ")[0]) or parent) if first_only else parent
    child = _name(lead.get("childName"))
    return f"{child}'s family" if child else "New family"


def needs_human(state=None, now=None):
    """Owner Actions feed: [{id, title, why, ageSec, priority, contactId, ...}], most
    urgent first. ageSec = seconds since the top reason began (recomputed per call)."""
    st = state if state is not None else _load()
    now = now or time.time()
    items = []
    for lead in apply_stages(st.get("leads")):    # W2-5: enrolled/lost carry no reasons
        if not lead.get("reasons"):
            continue
        top = lead["reasons"][0]
        _text, verb, priority = REASONS[top["code"]]
        who = display_name(lead)
        items.append({
            "id": "daycare-lead:" + lead["contactId"],
            "title": f"{verb} {who} — {lead.get('center')}",
            "why": "; ".join(r["text"] for r in lead["reasons"]),
            "ageSec": max(0, int(now - (top.get("since") or lead.get("createdAt") or now * 1000) / 1000)),
            "priority": priority,
            "contactId": lead["contactId"],
            "business": "daycare",
            "center": lead.get("center"),
            "reasons": [r["code"] for r in lead["reasons"]],
            "ghlUrl": lead.get("ghlUrl") or "",
        })
    items.sort(key=lambda i: (_PRIORITY_RANK.get(i["priority"], 9), -i["ageSec"]))
    return items


# ── owner alerts (internal notification — never family contact) ──────────────
def _alert_key(lead, reason):
    return f"{lead['contactId']}:{reason['code']}:{reason.get('anchor') or ''}"


def _notify(text, data, key):
    """One bus alert to the operator + the line on Telegram. agent_bus alone does not
    reach Telegram (its notifier only forwards known event types), so this mirrors the
    watchdog: bus for the dashboard record, telegram_io.send for the phone. `text` may
    carry a parent's first name — Telegram only; the bus copy is name-free (id + codes)."""
    import agent_bus
    bus_text = ((f"Solomon · Leads — daycare lead needs you (contact {data['contactId']}): "
                 + ", ".join(data.get("reasons") or [])) if data.get("contactId") else text)
    agent_bus.send("solomon", "operator", "alert", bus_text, data)   # Solomon's lane
    try:
        import telegram_io
        telegram_io.send_biz("daycare", html.escape(text), dedupe_key="daycare-lead:" + key)
    except Exception:  # noqa: BLE001 — Telegram is best-effort; the bus record stands
        pass


# ── Grok routine-webhook pings (2026-12-05) ──────────────────────────────────
# Paid AI is off here; the owner's Grok bots own lead follow-up and only post Slack approval
# cards (they never text a family). These pings tell them about a lead. Inert unless
# FORGE_GROK_PING=1 + the URL/key env vars are set (grok_routine_ping). A Touch of Blessings
# only: never A Mother's Touch. Payloads carry ids, the parent's FIRST name, center and tags —
# never a phone, an email or a child's name. Read-only toward GHL. Never raises.
ATOB_GHL_LOCATION_ID = "4JIvZEmkY5EjTsDRnjBN"   # the A Touch of Blessings GHL sub-account
GROK_FORM_MIN_AGE = 10 * 60          # let GHL's own 1-minute speed-to-lead text go first
GROK_FORM_MAX_AGE = 48 * 3600        # older form leads are not "new" any more
GROK_PINGED_KEEP_DAYS = 7            # prune the once-per-contact dedupe after this
NEW_INQUIRY_TAG = "form-type-new-inquiry"
SPAM_ZIP_TAG = "zip-11111"


def _parent_first(lead):
    """The parent's first name for a Grok payload, else "New family" — never the child's name
    (display_name alone would fall back to "<child>'s family")."""
    return display_name({"parentName": lead.get("parentName")}, first_only=True)


def _atob_lead(lead):
    """True for an A Touch of Blessings lead row: not AMT, and on the ATOB GHL location when known."""
    loc = lead.get("locationId") or ""
    return (not lead.get("amt") and "1923" not in (lead.get("centerTag") or "")
            and (not loc or loc == ATOB_GHL_LOCATION_ID))


def _grok_needs_human(lead, new):
    """lead_needs_human -> the ATOB leads Grok bot, beside the owner alert. Never raises."""
    try:
        if not _atob_lead(lead):
            return False
        import grok_routine_ping
        return grok_routine_ping.post("need_a_human", {
            "contact_id": lead.get("contactId") or "",
            "name": _parent_first(lead),
            "first_name": _parent_first(lead),
            "center": lead.get("center") or "",
            "location_id": lead.get("locationId") or "",
            "reasons": [r["code"] for r in new],
            "reason_text": "; ".join(r["text"] for r in new),
            "ghl_url": lead.get("ghlUrl") or "",
        }, url_env="ATOB_GROK_LEADS_URL", key_env="ATOB_GROK_LEADS_KEY")
    except Exception as e:  # noqa: BLE001 — a ping never touches the owner alert
        print(f"[daycare_leads] grok needs-human ping skipped: {type(e).__name__}")
        return False


def _spam_contact(contact, tags):
    """Test/spam form fills: the zip-11111 tag, or a phone whose last 10 digits are one digit."""
    digits = "".join(ch for ch in str(contact.get("phone") or "") if ch.isdigit())[-10:]
    return SPAM_ZIP_TAG in tags or (bool(digits) and len(set(digits)) == 1)


def ping_new_form_leads(st, contacts, now):
    """new_form_lead -> the ATOB enrollment Grok bot, once per contact, for a NEW website
    inquiry 10 min – 48 h old. 8am–9pm ET only (outside it nothing is recorded, so the lead goes
    at 8am if still under 48 h). Mutates st["grokPinged"] {contactId: ms}; a failed or inert
    ping is not recorded, so the next sweep tries again. Returns the number pinged. Never raises."""
    sent = 0
    try:
        stamp = _ms(now)
        pinged = st.get("grokPinged") if isinstance(st.get("grokPinged"), dict) else {}
        cutoff = stamp - GROK_PINGED_KEEP_DAYS * 86400 * 1000
        pinged = {k: v for k, v in pinged.items() if isinstance(v, (int, float)) and v >= cutoff}
        st["grokPinged"] = pinged
        if not in_hours(now):
            return 0
        import grok_routine_ping
        for contact in contacts or []:
            try:
                cid = str(contact.get("id") or "")
                tags = _tags(contact)
                created = _sec(contact.get("dateAdded") or contact.get("createdAt"))
                if (not cid or cid in pinged or NEW_INQUIRY_TAG not in tags or tags & FAMILY_TAGS
                        or created is None
                        or not GROK_FORM_MIN_AGE <= now - created <= GROK_FORM_MAX_AGE
                        or _spam_contact(contact, tags)):
                    continue
                row = derive(contact, None, [], now)          # pure: no GET
                if not _atob_lead(row):
                    continue
                if grok_routine_ping.post("website_form_lead", {
                        "contact_id": cid,
                        "name": _parent_first(row),
                        "first_name": _parent_first(row),
                        "center": row.get("center") or "",
                        "location_id": row.get("locationId") or "",
                        "tags": sorted(tags),
                        "ghl_url": row.get("ghlUrl") or "",
                }, url_env="ATOB_GROK_ENROLL_URL", key_env="ATOB_GROK_ENROLL_KEY"):
                    pinged[cid] = stamp
                    sent += 1
            except Exception:  # noqa: BLE001 — one odd contact never stops the rest
                continue
    except Exception as e:  # noqa: BLE001 — a ping never loses the sweep
        print(f"[daycare_leads] grok form-lead ping skipped: {type(e).__name__}")
    return sent


def process_alerts(st, leads, now, send=None):
    """Alert ONCE per lead+reason episode when a lead newly needs a human. 8am–9pm ET only;
    outside the window new episodes are NOT recorded, so they alert at 8am if still open.
    First-ever run seeds the backlog silently plus one summary line. Mutates st; returns
    the number of alerts sent."""
    send = send or _notify
    alerted = st.setdefault("alerted", {})
    fresh = []
    for lead in leads:
        new = [r for r in lead.get("reasons") or [] if _alert_key(lead, r) not in alerted]
        if new:                           # reasons exist only on NEEDS_HUMAN leads
            fresh.append((lead, new))
    stamp = _ms(now)
    sent = 0
    if not st.get("seeded"):
        for lead, new in fresh:
            for r in new:
                alerted[_alert_key(lead, r)] = stamp
        st["seeded"] = True
        if fresh and in_hours(now):
            send(f"Solomon · Leads is live: {len(fresh)} lead(s) need a human — "
                 "open the Daycare dashboard.", {"type": "daycare_lead_summary",
                                                 "count": len(fresh)}, "seed")
            sent = 1
    elif in_hours(now):
        for lead, new in fresh:
            who = display_name(lead, first_only=True)
            send(f"Solomon · Leads — daycare lead needs you: {who} ({lead.get('center')}) — "
                 + "; ".join(r["text"] for r in new),
                 {"type": "daycare_lead", "contactId": lead["contactId"],
                  "reasons": [r["code"] for r in new]},
                 _alert_key(lead, new[0]))
            _grok_needs_human(lead, new)   # beside the alert, never instead; never raises
            for r in new:
                alerted[_alert_key(lead, r)] = stamp
            sent += 1
    cutoff = stamp - ALERT_KEEP_DAYS * 86400 * 1000
    st["alerted"] = {k: v for k, v in alerted.items() if v >= cutoff}
    return sent


# ── I/O: GHL reads (GET only) + state ────────────────────────────────────────
def _load():
    try:
        d = json.loads(STATE.read_text())
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001 — missing/corrupt state = fresh desk
        return {}


def _messages(client, conv):
    if not conv or not conv.get("id"):
        return []
    data = client.get(f"/conversations/{conv['id']}/messages", {"limit": 100})
    raw = data.get("messages", data) if isinstance(data, dict) else data
    if isinstance(raw, dict):
        raw = raw.get("messages", [])
    return [m for m in (raw or []) if isinstance(m, dict)]


def _tasks(client, contact_id):
    data = client.get(f"/contacts/{contact_id}/tasks")
    return [t for t in ((data.get("tasks") if isinstance(data, dict) else None) or [])
            if isinstance(t, dict)]


def _conversation(client, contact_id):
    """One contact's newest conversation (GET), or {} when it has none."""
    data = client.get("/conversations/search", {
        "locationId": client.location_id, "contactId": contact_id, "limit": 1,
        "sortBy": "last_message_date"})
    convs = (data.get("conversations") if isinstance(data, dict) else None) or []
    return convs[0] if convs and isinstance(convs[0], dict) else {}


def _retry_after(e):
    """Seconds GHL asked us to wait on a 429 (Retry-After, delta-seconds), else one interval."""
    try:
        return min(max(1, int(str(e.headers.get("Retry-After")).strip())), 86400)
    except (AttributeError, TypeError, ValueError):
        return INTERVAL


def collect(client, now, raw=None):
    """Read the daycare GHL location -> (lead rows, per-lead fetch failures, truncated).
    GET only. truncated = the contact page cap was hit, so older contacts went unread.
    raw: optional list that receives the raw contacts (the Grok new_form_lead ping)."""
    contacts = list(daycare_ghl.iter_contacts(client, max_pages=CONTACT_PAGES,
                                              page_size=PAGE_SIZE))
    if raw is not None:
        raw.extend(contacts)
    convs = client.get("/conversations/search", {
        "locationId": client.location_id, "limit": 100, "sortBy": "last_message_date"})
    by_contact = {}
    for c in (convs.get("conversations") if isinstance(convs, dict) else None) or []:
        by_contact.setdefault(c.get("contactId"), c)      # newest conversation wins
    leads, failed, lookups = [], 0, 0
    for contact in contacts:
        contact.setdefault("locationId", client.location_id)
        cid = contact.get("id")
        tags = _tags(contact)
        conv = by_contact.get(cid)
        last_at = _sec((conv or {}).get("lastMessageDate")) or 0
        created = _sec(contact.get("dateAdded")) or 0
        try:
            if tags & FAMILY_TAGS:
                # W2-5: a lead that BECAME a family stays on the desk as ENROLLED (tag_stage)
                # for the enrollment count — zero GETs, no thread, so no reasons, no alerts.
                if tags & LEAD_TAGS and max(created, last_at) >= now - LOOKBACK_DAYS * 86400:
                    leads.append(derive(contact, None, [], now))
                continue                  # an enrolled family is not a lead any more
            if tags & LEAD_TAGS:
                if max(created, last_at) < now - LOOKBACK_DAYS * 86400:
                    continue
                if conv is None and lookups < CONV_LOOKUPS:
                    lookups += 1          # thread older than the location-wide window
                    conv = _conversation(client, cid)       # {} = looked: no thread at all
                msgs = _messages(client, conv) if conv is not None else None  # None = unknown
                leads.append(derive(contact, msgs, _tasks(client, cid), now))
            elif (conv and not any(t.startswith(daycare_ghl.LOCATION_PREFIX) for t in tags)
                  and last_at >= now - CHAT_DAYS * 86400):
                msgs = _messages(client, conv)
                kind = _chat_kind(msgs)
                if kind:
                    leads.append(derive(contact, msgs, [], now, kind=kind))
        except Exception as e:  # noqa: BLE001 — one bad lead never kills the sweep...
            if getattr(e, "code", None) == 429:
                raise                     # ...but a rate limit does: stop hammering GHL
            failed += 1
    leads.sort(key=lambda l: (l["stage"] != "NEEDS_HUMAN", -(l.get("createdAt") or 0)))
    return leads, failed, len(contacts) >= CONTACT_PAGES * PAGE_SIZE


def run_once(client, now=None, send=None):
    """One sweep: read GHL, derive, save, alert. Returns the saved state."""
    now = now or time.time()
    error = None
    leads = failed = backoff = None
    truncated = False
    raw = []                                      # raw contacts for the Grok form-lead ping
    if client is None or not getattr(client, "configured", False):
        error = "Daycare GHL not configured — add GHL_API_KEY + GHL_LOCATION_ID to daycare.env."
    else:
        held = _load()
        if now < (held.get("backoffUntil") or 0) / 1000:
            return held       # inside GHL's Retry-After: zero GETs; the 429 error stands
        try:
            leads, failed, truncated = collect(client, now, raw)
        except Exception as e:  # noqa: BLE001 — type + HTTP code only; never a body/token
            code = getattr(e, "code", None)
            error = f"GHL read failed: {type(e).__name__}{f' {code}' if code else ''}"
            if code == 429:
                backoff = _retry_after(e)
                error += f" — rate-limited, backing off {backoff}s"
    with _LOCK:
        st = _load()
        st["lastRunAt"] = _ms(now)
        st["backoffUntil"] = _ms(now + backoff) if backoff else None
        if leads is not None:
            st["leads"] = leads                   # raw rows; stages overlay at read time
            shown = apply_stages(leads)           # W2-5: closed leads never alert
            st["kpis"] = kpis(shown, now)
            st["lastOkAt"] = _ms(now)
            error = f"{failed} lead(s) could not be read this sweep" if failed else None
            # Not an error (the sweep worked) — a note so a growing location shows up.
            st["note"] = (f"Contact list hit the {CONTACT_PAGES * PAGE_SIZE}-contact cap — "
                          "older contacts were not scanned." if truncated else None)
            try:
                process_alerts(st, shown, now, send)
            except Exception as e:  # noqa: BLE001 — an alert failure never loses the sweep
                error = f"alert failed: {type(e).__name__}"
            ping_new_form_leads(st, raw, now)     # Grok new_form_lead; never raises
        st["error"] = error          # on failure the previous leads stay, marked stale
        forge_atomic.atomic_write_json(STATE, st)
    print(f"[daycare_leads] sweep: {len(leads) if leads is not None else 'n/a'} leads, "
          f"{(st.get('kpis') or {}).get('needsHuman', 0)} need a human"
          + (f", error: {error}" if error else ""))
    return st


def view():
    """GET /api/daycare/leads payload. Reads state only — no network on the request path."""
    st = _load()
    leads = apply_stages(st.get("leads"))     # W2-5: a one-tap mark shows immediately
    error = st.get("error") or st.get("note")
    if not st.get("lastRunAt"):
        error = error or ("The lead sweep has not run yet — it reads GHL every 15 min on "
                          "the box (loops are off on a UI-only machine).")
    return {
        "ok": True,
        "kpis": kpis(leads),
        "leads": leads,
        "needsHuman": needs_human(st),
        "lastRunAt": st.get("lastRunAt"),
        "lastOkAt": st.get("lastOkAt"),
        "error": error,
    }


_SHARE_EVERY = 6 * 3600
_share_at = 0.0


def _maybe_share_ads():
    """Solomon -> Eco coaching with the daycare's real ad results (zero Claude, deduped, best-effort)."""
    global _share_at
    if time.time() - _share_at < _SHARE_EVERY:
        return
    _share_at = time.time()
    try:
        import daycare_growth
        daycare_growth.share_ad_results()
    except Exception as e:  # noqa: BLE001 — coaching must never hurt the lead sweep
        print(f"[daycare_leads] ad share: {type(e).__name__}: {str(e)[:100]}")


def run_forever(client):
    """Background loop (thread name `daycare_leads`). Skips work while the crew is
    clocked out; beats the heartbeat every tick either way."""
    last = (_load().get("lastRunAt") or 0) / 1000
    time.sleep(max(0, min(INTERVAL, last + INTERVAL - time.time())))   # deploys restart often
    while True:
        err = None
        try:
            if not forge_ops.paused():
                err = run_once(client).get("error")
        except Exception as e:  # noqa: BLE001
            err = type(e).__name__
        forge_heartbeat.beat("daycare_leads", INTERVAL, "Solomon · Leads", error=err)
        _maybe_share_ads()
        time.sleep(INTERVAL)
