"""test_grok_routine_ping.py — the Grok routine-webhook ping and its two daycare_leads hooks, offline.

Covers: grok_routine_ping.post is inert without FORGE_GROK_PING=1 + https URL + key; posts the
right JSON with Bearer auth; never raises and never logs the key or URL; refuses redirects.
daycare_leads: lead_needs_human rides beside a fresh owner alert (not the seed, not AMT, not
another GHL location, never breaks the alert); new_form_lead fires once per contact, 10 min –
48 h old, in hours only, skips spam / AMT / families, and is wired into run_once.

Run from `forge rei/`:  FORGE_MARCUS=0 python3 test_grok_routine_ping.py
"""
import json
import logging
import os
import tempfile
import urllib.error
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from unittest import mock

import daycare_ghl
import daycare_leads as dl
import grok_routine_ping as gp

ET = dl.ET
# Hermetic: never read/write the real state, stage marks or child ledger.
_TMP = Path(tempfile.mkdtemp())
dl.STATE = _TMP / "daycare_leads.json"
dl.STAGES_STATE = _TMP / "daycare_lead_stages.json"
daycare_ghl._FORM_CHILD_STATE = _TMP / "daycare_form_children.json"

CF_PARENT = "68zgbWrCHH0e9OIyuRJx"          # enroll.js GHL_FIELD.parentName
ATOB_LOC = dl.ATOB_GHL_LOCATION_ID
URL = "https://grok.example.test/hook?token=QUERYSECRET"
KEY = "sk-test-KEYSECRET"
ON = {"FORGE_GROK_PING": "1", "T_URL": URL, "T_KEY": KEY}


def et(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=ET).timestamp()


def iso(ts):
    return datetime.fromtimestamp(ts, ET).isoformat()


NOW = et(2026, 9, 22, 11, 0)                 # a Tuesday, 11:00 ET (in hours)
NIGHT = et(2026, 9, 22, 23, 0)


# ── grok_routine_ping.post ───────────────────────────────────────────────────
class FakeResp:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeOpener:
    def __init__(self, exc=None, status=200):
        self.exc, self.status, self.reqs = exc, status, []

    def open(self, req, timeout=None):
        self.reqs.append((req, timeout))
        if self.exc:
            raise self.exc
        return FakeResp(self.status)


@contextmanager
def opener(fake, env):
    """Swap the module's opener and set exactly `env` for the ping's variables."""
    clean = {k: v for k, v in os.environ.items() if k not in ("FORGE_GROK_PING", "T_URL", "T_KEY")}
    with mock.patch.dict(os.environ, {**clean, **env}, clear=True), \
            mock.patch.object(gp, "_OPENER", fake):
        yield fake


def send(**kw):
    return gp.post("lead_needs_human", {"contact_id": "c1"}, url_env="T_URL", key_env="T_KEY", **kw)


def test_inert_without_switch_env_or_https():
    for env in ({},                                                  # nothing set
                {"T_URL": URL, "T_KEY": KEY},                        # switch missing
                {**ON, "FORGE_GROK_PING": "0"},                      # switch off
                {**ON, "FORGE_GROK_PING": "true"},                   # only "1" counts
                {"FORGE_GROK_PING": "1", "T_KEY": KEY},              # URL missing
                {"FORGE_GROK_PING": "1", "T_URL": URL},              # key missing
                {**ON, "T_KEY": "   "},                              # blank key
                {**ON, "T_URL": "http://grok.example.test/hook"},    # not https
                {**ON, "T_URL": "ftp://grok.example.test/hook"}):
        with opener(FakeOpener(), env) as fake:
            assert send() is False, env
            assert fake.reqs == [], env                              # no network at all


def test_posts_json_with_bearer():
    with opener(FakeOpener(), ON) as fake:
        assert send(timeout=7) is True
    (req, timeout), = fake.reqs
    assert timeout == 7 and req.get_method() == "POST" and req.full_url == URL
    assert req.get_header("Authorization") == "Bearer " + KEY
    assert req.get_header("Content-type") == "application/json"
    body = json.loads(req.data.decode())
    assert body["event"] == "lead_needs_human" and body["source"] == "forge-reios"
    assert body["contact_id"] == "c1"
    sent_at = datetime.fromisoformat(body["sent_at"])
    assert sent_at.utcoffset().total_seconds() == 0                  # ISO, UTC


def test_never_raises_and_never_logs_secrets():
    records = []
    handler = logging.Handler()
    handler.emit = records.append
    gp._log.addHandler(handler)
    try:
        for exc in (urllib.error.URLError("dns down"), TimeoutError("slow"), ValueError("odd"),
                    urllib.error.HTTPError(URL, 401, "Unauthorized", {}, None)):
            with opener(FakeOpener(exc=exc), ON):
                assert send() is False, exc
        with opener(FakeOpener(status=204), ON):
            assert send() is True                                    # any 2xx is fine
    finally:
        gp._log.removeHandler(handler)
    assert len(records) == 4
    lines = " ".join(r.getMessage() for r in records)
    assert "401" in lines and "URLError" in lines
    for secret in (KEY, "KEYSECRET", "QUERYSECRET", "grok.example.test"):
        assert secret not in lines, lines


def test_redirects_are_refused():
    # urllib would forward the Bearer header to a redirect target; the handler refuses all.
    assert gp._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://evil.test/") is None


# ── daycare_leads: lead_needs_human beside the owner alert ───────────────────
@contextmanager
def capture_pings(result=True, raises=None):
    calls = []

    def fake_post(event, payload, *, url_env, key_env, timeout=10):
        calls.append({"event": event, "payload": payload, "url_env": url_env, "key_env": key_env})
        if raises:
            raise raises
        return result
    with mock.patch.object(gp, "post", fake_post):
        yield calls


def lead_contact(tags=(), cid="c1", loc=ATOB_LOC, created=None, phone="+12155550123"):
    return {"id": cid, "locationId": loc, "firstName": "Ava", "lastName": "Smith",
            "email": "parent@example.com", "phone": phone,
            "dateAdded": iso(created if created is not None else NOW - 20 * 60),
            "tags": ["website-lead", "form-type-new-inquiry", "loc-921-n-18th", *tags],
            "customFields": [{"id": CF_PARENT, "value": "Jordan Smith"}]}


def needs_human_row(tags=(), cid="c1", loc=ATOB_LOC):
    row = dl.derive(lead_contact(("pref-call-30", *tags), cid=cid, loc=loc), [], [], NOW)
    assert row["reasons"], row                                      # pref_call -> NEEDS_HUMAN
    return row


def test_needs_human_pings_beside_fresh_alert():
    alerts = []
    st = {"seeded": True}
    with capture_pings() as calls:
        sent = dl.process_alerts(st, [needs_human_row()], NOW, lambda *a: alerts.append(a))
    assert sent == 1 and len(alerts) == 1                           # the owner alert is unchanged
    assert alerts[0][0].startswith("Solomon · Leads — daycare lead needs you: Jordan (921 N 18th St)")
    (call,) = calls
    assert call["event"] == "need_a_human"
    assert (call["url_env"], call["key_env"]) == ("ATOB_GROK_LEADS_URL", "ATOB_GROK_LEADS_KEY")
    p = call["payload"]
    assert p == {"contact_id": "c1", "name": "Jordan", "first_name": "Jordan", "center": "921 N 18th St",
                 "location_id": ATOB_LOC, "reasons": ["pref_call"],
                 "reason_text": dl.REASONS["pref_call"][0],
                 "ghl_url": f"https://app.gohighlevel.com/v2/location/{ATOB_LOC}/contacts/detail/c1"}
    blob = json.dumps(p)
    for pii in ("Ava", "Smith", "2155550123", "parent@example.com"):  # no child name, surname, phone, email
        assert pii not in blob, pii
    # Same episode next sweep: no alert, no ping.
    with capture_pings() as calls:
        dl.process_alerts(st, [needs_human_row()], NOW + 900, lambda *a: alerts.append(a))
    assert calls == [] and len(alerts) == 1


def test_needs_human_never_names_the_child():
    row = needs_human_row()
    row["parentName"] = ""                                          # no parent name on file
    with capture_pings() as calls:
        dl.process_alerts({"seeded": True}, [row], NOW, lambda *a: None)
    assert calls[0]["payload"]["first_name"] == "New family"
    assert "Ava" not in json.dumps(calls[0]["payload"])


def test_needs_human_not_on_seed_amt_other_location_or_night():
    cases = [
        ({}, [needs_human_row()], NOW),                             # first-ever run = silent seed
        ({"seeded": True}, [needs_human_row(("entity-amt",))], NOW),
        ({"seeded": True}, [needs_human_row(("loc-1923-cecil-b-moore",))], NOW),
        ({"seeded": True}, [needs_human_row(loc="OTHERLOCATION")], NOW),
        ({"seeded": True}, [needs_human_row()], NIGHT),              # outside 8am-9pm: no alert, no ping
    ]
    for st, rows, now in cases:
        with capture_pings() as calls:
            dl.process_alerts(st, rows, now, lambda *a: None)
        assert calls == [], (st, rows[0].get("centerTag"), now)
    # The AMT lead still gets the owner's own alert (behaviour unchanged).
    alerts = []
    with capture_pings() as calls:
        dl.process_alerts({"seeded": True}, [needs_human_row(("entity-amt",))], NOW,
                          lambda *a: alerts.append(a))
    assert calls == [] and len(alerts) == 1


def test_ping_failure_never_breaks_the_alert():
    for raises in (RuntimeError("boom"), urllib.error.URLError("down")):
        alerts, st = [], {"seeded": True}
        with capture_pings(raises=raises):
            sent = dl.process_alerts(st, [needs_human_row()], NOW, lambda *a: alerts.append(a))
        assert sent == 1 and len(alerts) == 1 and st["alerted"], raises


# ── daycare_leads: new_form_lead ─────────────────────────────────────────────
def test_new_form_lead_fires_once():
    st = {}
    contact = lead_contact()
    with capture_pings() as calls:
        assert dl.ping_new_form_leads(st, [contact], NOW) == 1
        assert dl.ping_new_form_leads(st, [contact], NOW + 900) == 0     # deduped
    (call,) = calls
    assert call["event"] == "website_form_lead"
    assert (call["url_env"], call["key_env"]) == ("ATOB_GROK_ENROLL_URL", "ATOB_GROK_ENROLL_KEY")
    p = call["payload"]
    assert p["contact_id"] == "c1" and p["first_name"] == "Jordan" and p["center"] == "921 N 18th St"
    assert p["location_id"] == ATOB_LOC and p["ghl_url"].endswith("/contacts/detail/c1")
    assert p["tags"] == sorted(["website-lead", "form-type-new-inquiry", "loc-921-n-18th"])
    assert set(p) == {"contact_id", "name", "first_name", "center", "location_id", "tags", "ghl_url"}
    for pii in ("Ava", "Smith", "2155550123", "parent@example.com"):
        assert pii not in json.dumps(p), pii
    assert "c1" in st["grokPinged"]
    # Pruned after 7 days.
    dl.ping_new_form_leads(st, [], NOW + 8 * 86400)
    assert st["grokPinged"] == {}


def test_new_form_lead_age_window():
    for age, want in ((5 * 60, 0), (10 * 60 - 1, 0), (10 * 60, 1), (47 * 3600, 1), (49 * 3600, 0)):
        with capture_pings():
            got = dl.ping_new_form_leads({}, [lead_contact(created=NOW - age)], NOW)
        assert got == want, (age, got)
    no_date = lead_contact()
    no_date.pop("dateAdded")
    with capture_pings() as calls:
        dl.ping_new_form_leads({}, [no_date], NOW)
    assert calls == []


def test_new_form_lead_skips():
    skip = {
        "spam zip": lead_contact(("zip-11111",)),
        "spam phone": lead_contact(phone="+1 (111) 111-1111"),
        "spam phone 2": lead_contact(phone="2222222222"),
        "amt tag": lead_contact(("entity-amt",)),
        "amt loc": lead_contact(("loc-1923-cecil-b-moore",)),
        "other location": lead_contact(loc="OTHERLOCATION"),
        "family": lead_contact(("enrolled",)),
        "not a new inquiry": {**lead_contact(), "tags": ["website-lead", "loc-921-n-18th"]},
    }
    for name, contact in skip.items():
        with capture_pings() as calls:
            dl.ping_new_form_leads({}, [contact], NOW)
        assert calls == [], name
    # A real lead with no phone still goes (no phone is not "all one digit").
    with capture_pings() as calls:
        dl.ping_new_form_leads({}, [lead_contact(phone="")], NOW)
    assert len(calls) == 1


def test_new_form_lead_night_and_failure_not_recorded():
    st = {}
    with capture_pings() as calls:
        assert dl.ping_new_form_leads(st, [lead_contact(created=NIGHT - 3600)], NIGHT) == 0
    assert calls == [] and st["grokPinged"] == {}
    with capture_pings(result=False) as calls:                          # inert or failed post
        assert dl.ping_new_form_leads(st, [lead_contact()], NOW) == 0
    assert len(calls) == 1 and st["grokPinged"] == {}                    # tried again next sweep
    with capture_pings(raises=RuntimeError("boom")):
        assert dl.ping_new_form_leads(st, [lead_contact()], NOW) == 0    # never raises


class FakeGHL:
    """GET-only stand-in: any write would raise AttributeError."""
    configured = True
    location_id = ATOB_LOC

    def __init__(self, contacts):
        self.contacts = contacts

    def get(self, path, params=None):
        if path == "/contacts/":
            return {"contacts": self.contacts, "meta": {}}
        if path == "/conversations/search":
            return {"conversations": []}
        if path.endswith("/tasks"):
            return {"tasks": []}
        raise AssertionError("unexpected GET " + path)


def test_run_once_wires_new_form_lead():
    dl.STATE.unlink(missing_ok=True)
    contacts = [lead_contact(cid="f1"), lead_contact(cid="f2", created=NOW - 120)]   # f2: too new
    with capture_pings() as calls:
        st = dl.run_once(FakeGHL(contacts), now=NOW, send=lambda *a: None)
        dl.run_once(FakeGHL(contacts), now=NOW + 900, send=lambda *a: None)       # f2 now 17 min old
        dl.run_once(FakeGHL(contacts), now=NOW + 1800, send=lambda *a: None)
    assert st["error"] is None
    assert [(c["event"], c["payload"]["contact_id"]) for c in calls] == [
        ("website_form_lead", "f1"), ("website_form_lead", "f2")], calls
    assert set(dl._load()["grokPinged"]) == {"f1", "f2"}
    dl.STATE.unlink(missing_ok=True)


if __name__ == "__main__":
    import sys
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("ok  ", name)
            except Exception as e:  # noqa: BLE001
                failed += 1
                print("FAIL", name, "-", type(e).__name__, e)
    sys.exit(1 if failed else 0)
