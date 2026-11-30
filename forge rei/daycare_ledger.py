"""daycare_ledger.py — one read-only timeline per family + a nightly digest. Texts, calls, messages,
payments and reply drafts in one place, so a bot that cannot call tools (the Grok web bot) is handed
the history in its prompt, and the owner gets one short Slack digest at night.

  family_timeline(cid)      -> {"events": [newest first], "errors": ["source: ErrorType", ...]}
  timeline_block(cid)       -> plain-text "FAMILY TIMELINE" for a prompt (no amounts unless asked)
  daily_digest(site=None)   -> counts + up to 5 names per bucket, ATOB sites only
  digest_text(d)            -> the Slack message, at most 4 short lines

Sources, each wrapped on its own (one failing never hides the others):
  ghl       GHL contact + conversation messages (SMS, calls, voicemail, other channels)  daycare_replies / daycare_leads readers
  drafts    the Reply Desk store (marcus_state/daycare_replies.json), one latest draft per contact
  payments  Stripe fee links (exact join: the link's ghl_contact_id) + Supabase invoices (join: the child's
            full name, inside the family's own center). Both read through the lane's admin session.
Nothing is written, sent or created. A Mother's Touch (1923) is its own legal entity: its families get no
payment events (no Stripe account of its own) and it is never counted in the ATOB digest.
Site comes from the family's loc- tag or the invoice's center id (the boards, slack_rooms.site_cards for the
digest), never from message text. Heavy modules are imported lazily so a missing one is one source's error.
ponytail: reads are cached 5 min and the digest runs inside the pipeline thread once a night (a few
network calls); move to its own thread if it ever gets slow.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone

TTL = 300
MAX_TEXT = 240
MAX_BLOCK = 1200
DAY = 86400
LOOKBACK = 7 * DAY               # an older unanswered text is the Lead Desk's problem (same as daycare_replies)
_CACHE: dict = {}
_KEYS = ("payments_received", "payments_overdue", "texts_unanswered", "calls_unanswered", "drafts_waiting")


# ── small helpers ─────────────────────────────────────────────────────────────
def _cached(name, fn):
    """5 min for a good read, 60 s for a failure (a down source is not hammered once per reply draft)."""
    hit = _CACHE.get(name)
    if hit and time.time() - hit[0] < (60 if isinstance(hit[1], Exception) else TTL):
        if isinstance(hit[1], Exception):
            raise hit[1]
        return hit[1]
    try:
        val = fn()
    except Exception as e:  # noqa: BLE001
        _CACHE[name] = (time.time(), e)
        raise
    _CACHE[name] = (time.time(), val)
    return val


def _sec(v):
    import daycare_leads
    return daycare_leads._sec(v)


def _flat(s, n=MAX_TEXT):
    return " ".join(str(s or "").split())[:n]


def _first(name):
    return str(name or "").strip().split(" ")[0]


def _key(name):
    return "".join(ch for ch in str(name or "").lower() if ch.isalnum())


def _label(parent, child):
    p, c = _first(parent), _first(child)
    return f"{p} ({c})" if p and c and p.lower() != c.lower() else (p or c or "?")


def _centers():
    """{Supabase center id: site} for the two A Touch of Blessings sites. A Mother's Touch is absent on purpose."""
    import daycare_ghl
    t = daycare_ghl.LOCATION_ID_BY_TAG
    return {t["loc-921-n-18th"]: "atob-one", t["loc-2318-cecil-b-moore"]: "atob-two"}


def _site(contact):
    """'atob-one' | 'atob-two' | 'amt' | None from the contact's own loc- tags (never from text)."""
    import slack_rooms
    tags = {str(t).strip().lower() for t in (contact or {}).get("tags") or []}
    locs = sorted(t for t in tags if t.startswith("loc-"))
    if "entity-amt" in tags or any("1923" in t for t in locs):
        return "amt"
    return slack_rooms.SITE_BY_CENTER.get(locs[0]) if len(locs) == 1 else None


# ── source readers (raw, patched in tests) ────────────────────────────────────
def _client():
    import daycare_center_tag
    c = daycare_center_tag._live_client()
    if c is None:
        raise RuntimeError("no daycare GHL client")
    return c


def _session():
    import connector
    s = connector._daycare_start_session()
    if s is None:
        raise RuntimeError("no daycare session")
    return s


def _read_ghl(cid):
    """-> (contact dict, raw messages). Two or three GETs, no writes."""
    import daycare_leads
    import daycare_replies
    c = _client()
    return daycare_replies._contact(c, cid), daycare_leads._messages(c, daycare_leads._conversation(c, cid))


def _read_drafts():
    import daycare_replies
    return daycare_replies._load().get("drafts") or {}


def _read_fees():
    """Fee-link rows ({contactId, family, label, status, paidAt, lastActivity, amountCents, center}) for both
    ATOB centers, through daycare_fees.list_fees (Stripe is the source of truth). A Mother's Touch is never asked."""
    import daycare_fees
    sess, rows = _session(), []
    for center in _centers():
        for r in daycare_fees.list_fees(sess, {"location_id": [center]}).get("fees") or []:
            rows.append(dict(r, center=center))
    return rows


def _read_invoices():
    """Normalized invoice rows for both ATOB centers (Supabase, RLS-scoped by standing in each center)."""
    import daycare_supabase as s
    sess, out = _session(), []
    for center in _centers():
        with s.at_location(sess, center):
            for i in s.get_billing(sess).get("invoices") or []:
                ch, g = i.get("children") or {}, i.get("guardian") or i.get("profiles") or {}
                paid = [p for p in i.get("payments") or [] if (p.get("status") or "succeeded") == "succeeded"]
                out.append({"center": center, "status": str(i.get("status") or ""),
                            "due_on": str(i.get("due_on") or "")[:10],
                            "cents": int(round(float(i.get("amount") or 0) * 100)),
                            "child": " ".join(x for x in (ch.get("first_name"), ch.get("last_name")) if x),
                            "parent_first": g.get("first_name") or "",
                            "paid_at": max((str(p.get("paid_at") or "") for p in paid), default="")})
    return out


def _read_convs():
    """The newest 100 daycare conversations (one GET): who texted or called last."""
    c = _client()
    data = c.get("/conversations/search", {"locationId": c.location_id, "limit": 100, "sortBy": "last_message_date"})
    return [x for x in (data.get("conversations") if isinstance(data, dict) else None) or [] if isinstance(x, dict)]


# ── timeline ──────────────────────────────────────────────────────────────────
def _msg_event(m, site):
    ts = _sec(m.get("dateAdded") or m.get("date"))
    d = m.get("direction")
    mtype = str(m.get("messageType") or m.get("type") or "").upper()
    if ts is None or d not in ("inbound", "outbound") or "ACTIVITY" in mtype:
        return None
    dr = "in" if d == "inbound" else "out"
    body = _flat(m.get("body"))
    call = (m.get("meta") or {}).get("call") or {}
    status = str(call.get("status") or m.get("status") or "")
    if "CALL" in mtype or "VOICEMAIL" in mtype:      # ASSUMPTION: GHL types it TYPE_CALL (see daycare_leads._events)
        what = "voicemail" if "VOICEMAIL" in mtype else f"{'inbound' if dr == 'in' else 'outbound'} call"
        return {"ts": ts, "kind": "call", "dir": dr, "text": (what + (f": {body}" if body else ""))[:MAX_TEXT],
                "status": status, "site": site}
    if "SMS" in mtype or not mtype:
        return {"ts": ts, "kind": "sms_" + dr, "dir": dr, "text": body, "status": status, "site": site}
    label = mtype.replace("TYPE_", "").lower()
    return {"ts": ts, "kind": "message", "dir": dr, "text": f"[{label}] {body}"[:MAX_TEXT], "status": status, "site": site}


def _draft_events(cid, site):
    d = _read_drafts().get(cid)
    if not d:
        return []
    ts = (d.get("createdAt") or d.get("inboundAt") or 0) / 1000
    text = _flat(d.get("draft")) or f"(no text: {d.get('action') or 'no reply'})"
    return [{"ts": ts, "kind": "draft", "dir": "out", "text": text, "status": str(d.get("status") or ""), "site": site}]


def _pay_event(ts, text, status, cents, site):
    return {"ts": ts or 0, "kind": "payment", "dir": "", "text": text, "status": status, "site": site,
            "amount_cents": cents}


def _payment_events(cid, contact, site):
    """Fee links by ghl_contact_id; invoices by the child's full name inside the family's own center.
    Status and date only in `text` — the amount rides in amount_cents. AMT families get none."""
    if site == "amt":
        raise RuntimeError("A Mother's Touch payments are not read here")
    out = []                                                # site None: fee links by contact id only
    for r in _cached("fees", _read_fees):
        if r.get("contactId") == cid:
            paid = r.get("status") == "paid"
            out.append(_pay_event(_sec(r.get("paidAt")) if paid else _sec(r.get("lastActivity")),
                                  f"{str(r.get('label') or 'fee').capitalize()} "
                                  + ("paid" if paid else "link sent, not paid yet"),
                                  "paid" if paid else "unpaid", r.get("amountCents"), site))
    me = _key(contact.get("name") or contact.get("contactName")
              or " ".join(x for x in (contact.get("firstName"), contact.get("lastName")) if x))
    mine = {c for c, s in _centers().items() if s == site}
    rows = [i for i in (_cached("invoices", _read_invoices) if me else [])
            if i["center"] in mine and _key(i["child"]) == me]
    # ponytail: no stable id on invoices, so a child name shared by two families is ambiguous: show neither
    if len({_key(i["parent_first"]) for i in rows}) > 1:
        rows = []
    for i in rows:
        if i["status"] in ("paid", "due", "overdue"):
            paid = i["status"] == "paid"
            due = f", due {i['due_on']}" if i["due_on"] else ""
            ts = _sec(i["paid_at"]) if paid else _sec(i["due_on"])
            out.append(_pay_event(ts, "Invoice paid" if paid else f"Invoice {i['status']}{due}", i["status"], i["cents"], site))
    return out


def family_timeline(contact_id: str, limit: int = 15) -> dict:
    """-> {"events": [newest first], "errors": ["source: ErrorType"]}. Event keys: ts (epoch s), kind
    (sms_in|sms_out|call|message|payment|draft|note), dir (in|out|''), text (<=240), status, site; payment
    events also carry amount_cents. One source failing never hides the others."""
    cid = str(contact_id or "").strip()
    events, errors, contact, site = [], [], {}, None
    try:
        contact, msgs = _read_ghl(cid)
        site = _site(contact)
        events += [e for e in (_msg_event(m, site) for m in msgs) if e]
    except Exception as e:  # noqa: BLE001 — type only: the text could carry a phone number
        errors.append(f"ghl: {type(e).__name__}")
    try:
        events += _draft_events(cid, site)
    except Exception as e:  # noqa: BLE001
        errors.append(f"drafts: {type(e).__name__}")
    try:
        events += _payment_events(cid, contact or {}, site)
    except Exception as e:  # noqa: BLE001
        errors.append(f"payments: {type(e).__name__}")
    events.sort(key=lambda e: e["ts"], reverse=True)
    return {"events": events[:max(1, int(limit or 15))], "errors": errors}


def _when(ts):
    if not ts:
        return "undated"
    try:
        from zoneinfo import ZoneInfo
        return datetime.fromtimestamp(ts, ZoneInfo("America/New_York")).strftime("%b %-d %H:%M")
    except Exception:  # noqa: BLE001 — no tz database: UTC, still readable
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%b %-d %H:%M UTC")


def timeline_block(contact_id: str, limit: int = 10, include_amounts: bool = False) -> str:
    """Plain text for a prompt, oldest -> newest, one line per event, <= ~1200 chars (oldest lines drop first).
    include_amounts=False (default) keeps balances out of anything parent-facing; True is for owner cards."""
    t = family_timeline(contact_id, limit)
    lines = []
    for e in reversed(t["events"]):
        amt = ""
        if include_amounts and e.get("amount_cents") is not None:
            c = int(e["amount_cents"] or 0)
            amt = f" (${c // 100:,}" + ("" if c % 100 == 0 else f".{c % 100:02d}") + ")"
        who = {"in": "parent", "out": "us"}.get(e["dir"], "")
        lines.append(f"- {_when(e['ts'])} {e['kind']}{' ' + who if who else ''}"
                     f"{' [' + e['status'] + ']' if e['status'] else ''}: {e['text']}{amt}")
    tail = f"\n(not available: {', '.join(x.split(':')[0] for x in t['errors'])})" if t["errors"] else ""
    head = "FAMILY TIMELINE (oldest to newest)\n"
    while lines and len(head + "\n".join(lines) + tail) > MAX_BLOCK:
        lines.pop(0)
    return head + ("\n".join(lines) if lines else "nothing on record") + tail


# ── nightly digest ────────────────────────────────────────────────────────────
def _bucket(rows):
    names = [n for n in rows if n]
    return {"count": len(rows), "names": names[:5]}


def daily_digest(site=None) -> dict:
    """Counts + up to 5 names (first name + child only) per bucket, for one ATOB site or both (None).
    {site, payments_received, payments_overdue, texts_unanswered, calls_unanswered, drafts_waiting, errors,
    amt_excluded, unread}. Families come from slack_rooms.site_cards (board-proven site, AMT never in it)."""
    import slack_rooms
    d = {"site": site, "errors": [], "amt_excluded": True, "unread": False, **{k: _bucket([]) for k in _KEYS}}
    sites, note = slack_rooms.site_cards(None)
    if sites is None:
        d.update(unread=True, errors=[f"boards: {_flat(note, 80)}"])
        return d
    fam = {}                                                  # contactId -> (site, child name)
    for st, by in sites.items():
        for stage, cards in by.items():
            if (site is None or st == site) and stage.strip().lower() not in slack_rooms._SITE_SKIP:
                fam.update({c["contactId"]: (st, c.get("name")) for c in cards if c.get("contactId")})
    centers, now = _centers(), time.time()
    want = lambda s: s is not None and (site is None or s == site)   # noqa: E731

    def run(name, fn):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            d["errors"].append(f"{name}: {type(e).__name__}")
            return None

    drafts = run("drafts", _read_drafts) or {}
    d["drafts_waiting"] = _bucket([_label(x.get("parentName"), fam[cid][1]) for cid, x in drafts.items()
                                   if x.get("status") == "pending" and cid in fam])
    convs = run("texts", lambda: _cached("convs", _read_convs)) or []
    text_rows, call_rows = [], []
    for c in convs:
        cid, last = c.get("contactId"), _sec(c.get("lastMessageDate"))
        if cid not in fam or c.get("lastMessageDirection") != "inbound" or not last or now - last > LOOKBACK:
            continue
        kind = str(c.get("lastMessageType") or c.get("type") or "").upper()
        # ponytail: a completed (answered) inbound call also lands here; search rows carry no call status
        (call_rows if "CALL" in kind else text_rows if "SMS" in kind or not kind else []).append(_label("", fam[cid][1]))
    d["texts_unanswered"], d["calls_unanswered"] = _bucket(text_rows), _bucket(call_rows)
    inv = run("invoices", lambda: _cached("invoices", _read_invoices)) or []
    fees = run("fees", lambda: _cached("fees", _read_fees)) or []
    d["payments_overdue"] = _bucket([_label(i["parent_first"], i["child"]) for i in inv
                                     if i["status"] == "overdue" and want(centers.get(i["center"]))])
    got = [_label(i["parent_first"], i["child"]) for i in inv if want(centers.get(i["center"]))
           and (_sec(i["paid_at"]) or 0) > now - DAY]
    got += [_first(r.get("family")) for r in fees if r.get("status") == "paid" and want(centers.get(r.get("center")))
            and (_sec(r.get("paidAt")) or 0) > now - DAY]
    d["payments_received"] = _bucket(got)
    return d


def digest_text(d: dict) -> str:
    """The Slack message: employee style, plain text, at most 4 lines. Pure."""
    import slack_rooms
    if d.get("unread"):
        return "Ledger digest skipped: the pipeline boards have not been read yet, so sites cannot be proven."

    def part(label, key):
        b = d.get(key) or {}
        n = b.get("count") or 0
        return f"{label}: {n}" + (f" ({', '.join(b.get('names') or [])})" if n and b.get("names") else "") if n else ""

    site = d.get("site")
    who = slack_rooms.SITE_SHORT.get(site) or "All ATOB sites (A Mother's Touch not included)"
    pay = " ".join(x + "." for x in (part("Paid in the last day", "payments_received"), part("Overdue", "payments_overdue")) if x)
    ppl = " ".join(x + "." for x in (part("Unanswered texts", "texts_unanswered"),
                                     part("Calls with no reply", "calls_unanswered")) if x)
    n_dr, n_tx, n_ca = (d.get(k, {}).get("count") or 0 for k in ("drafts_waiting", "texts_unanswered", "calls_unanswered"))
    need = [f"tap the {n_dr} draft{'s' if n_dr != 1 else ''}" if n_dr else "",
            f"answer {n_tx} text{'s' if n_tx != 1 else ''}" if n_tx and not n_dr else "",
            f"call back {n_ca} famil{'ies' if n_ca != 1 else 'y'}" if n_ca else ""]
    need = ", ".join(x for x in need if x)
    last = ("Needs you: " + need + "." if need else "Nothing needs you tonight.") + (
        " Could not read: " + ", ".join(x.split(":")[0] for x in d["errors"]) + "." if d.get("errors") else "")
    lines = [f"{who}: {pay or 'no payment news.'}"]
    if ppl:
        lines.append(ppl)
    if n_dr:
        lines.append(f"Drafts waiting for your tap: {n_dr}.")
    lines.append(last)
    return "\n".join(lines[:4])
