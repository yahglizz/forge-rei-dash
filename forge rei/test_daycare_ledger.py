"""Self-check for daycare_ledger: timeline normalization + order, one failing source never hides the rest,
amounts only when asked, A Mother's Touch never merged, the digest counts and its 4-line cap, and the
nightly Slack tick. Every reader is mocked: no GHL, no Stripe, no Supabase, no Slack.
Run: python3 test_daycare_ledger.py"""
import os
import sys
import tempfile
import time
from datetime import datetime
from unittest import mock

if "slack_io" not in sys.modules:
    os.environ["FORGE_SLACK_CONFIG_DIR"] = tempfile.mkdtemp(prefix="slack_cfg_")

import daycare_ledger as dl  # noqa: E402
import slack_briefs  # noqa: E402
import slack_rooms  # noqa: E402

NOW = time.time()
C921 = "11111111-1111-1111-1111-111111111111"
C2318 = "22222222-2222-2222-2222-222222222222"
C1923 = "44444444-4444-4444-4444-444444444444"
CID, AMT_CID = "fam921contactid", "amtfamilycontactid"
CONTACT = {"id": CID, "name": "Maya Jones", "tags": ["loc-921-n-18th", "daycare family"]}


def ms(ago):
    return int((NOW - ago) * 1000)


def m(i, d, body, ago, mtype="TYPE_SMS", **extra):
    return {"id": f"m{i}", "direction": d, "body": body, "messageType": mtype, "dateAdded": ms(ago), **extra}


MSGS = [m(1, "inbound", "Hi, is my April tuition posted?", 3000),
        m(2, "outbound", "Yes, it is. " + "x" * 400, 2900),                       # long: must be cut to 240
        m(3, "inbound", "", 2000, mtype="TYPE_CALL", meta={"call": {"status": "no-answer"}}),
        m(4, "inbound", "Voicemail left", 1500, mtype="TYPE_VOICEMAIL"),
        m(5, "inbound", "hello from chat", 1000, mtype="TYPE_LIVE_CHAT"),
        m(6, "inbound", "", 900, mtype="TYPE_ACTIVITY_CONTACT")]                  # activity row: skipped
DRAFTS = {CID: {"contactId": CID, "status": "pending", "draft": "Hi! Tuition is posted.", "createdAt": ms(500),
                "inboundAt": ms(1000), "parentName": "Ana"}}
FEES = [{"contactId": CID, "label": "registration fee", "status": "paid", "paidAt": int(NOW - 4000),
         "lastActivity": None, "amountCents": 4900, "family": "Ana Jones", "center": C921},
        {"contactId": "someoneelse123", "label": "deposit", "status": "unpaid", "paidAt": None, "lastActivity": None,
         "amountCents": 9900, "family": "Bo Lee", "center": C921}]


def inv(center, child, status, due="2026-11-03", paid_at="", parent="Ana", cents=12000):
    return {"center": center, "status": status, "due_on": due, "cents": cents, "child": child,
            "parent_first": parent, "paid_at": paid_at}


INVS = [inv(C921, "Maya Jones", "overdue"),
        inv(C921, "Other Kid", "overdue", parent="Cara"),            # same center, different child
        inv(C2318, "Maya Jones", "overdue", parent="Dee")]           # same name, other center: not this family


def readers(ghl=(CONTACT, MSGS), drafts=DRAFTS, fees=FEES, invs=INVS):
    """Patch every source. A value that is an Exception instance is raised instead of returned."""
    def pick(v):
        def f(*a):
            if isinstance(v, Exception):
                raise v
            return v
        return f
    dl._CACHE.clear()
    return mock.patch.multiple(dl, _read_ghl=pick(ghl), _read_drafts=pick(drafts), _read_fees=pick(fees),
                               _read_invoices=pick(invs))


def test_normalize_and_order():
    with readers():
        t = dl.family_timeline(CID, 20)
    assert t["errors"] == [], t
    ev = t["events"]
    assert [e["ts"] for e in ev] == sorted((e["ts"] for e in ev), reverse=True), "newest first"
    kinds = [e["kind"] for e in ev]
    assert kinds.count("sms_in") == 1 and kinds.count("sms_out") == 1 and kinds.count("call") == 2, kinds
    assert "message" in kinds and "draft" in kinds and kinds.count("payment") == 2, kinds
    assert all(len(e["text"]) <= 240 for e in ev)
    assert all(set(e) >= {"ts", "kind", "dir", "text", "status", "site"} for e in ev)
    call = next(e for e in ev if e["kind"] == "call" and e["status"] == "no-answer")
    assert call["dir"] == "in" and "call" in call["text"], call
    assert not any("ACTIVITY" in e["text"] for e in ev)
    pays = [e for e in ev if e["kind"] == "payment"]
    assert all("$" not in e["text"] and "4900" not in e["text"] and "120" not in e["text"] for e in pays)
    assert {e["amount_cents"] for e in pays} == {4900, 12000}, "amount rides in its own key"
    assert {e["status"] for e in pays} == {"paid", "overdue"}
    assert sum(1 for e in pays if e["status"] == "overdue") == 1, "only this child, only this center"
    assert all(e["site"] == "atob-one" for e in ev)
    with readers():
        assert [e["kind"] for e in dl.family_timeline(CID, 3)["events"]] == kinds[:3], "limit keeps the newest"
    print("ok normalize + order")


def test_one_source_down():
    with readers(fees=RuntimeError("stripe 502 secret-ish text")):
        t = dl.family_timeline(CID)
    assert t["errors"] == ["payments: RuntimeError"], t["errors"]        # type only, never the message
    assert any(e["kind"] == "sms_in" for e in t["events"]) and any(e["kind"] == "draft" for e in t["events"])
    with readers(ghl=TimeoutError("ghl")):
        t = dl.family_timeline(CID)
    assert t["errors"] == ["ghl: TimeoutError"], t["errors"]
    assert all(e["kind"] in ("draft", "payment") for e in t["events"]), "no GHL: only drafts + payments left"
    assert any(e["kind"] == "draft" for e in t["events"]), "drafts survive a GHL outage"
    with readers(drafts=ValueError("x"), fees=OSError("y"), invs=OSError("z")):
        t = dl.family_timeline(CID)
    assert len(t["errors"]) == 2 and any(e["kind"] == "sms_in" for e in t["events"]), t["errors"]
    block = dl.timeline_block(CID)
    assert "FAMILY TIMELINE" in block
    with readers(ghl=OSError("a"), drafts=OSError("b"), fees=OSError("c"), invs=OSError("d")):
        assert dl.family_timeline(CID)["events"] == []
        assert "not available" in dl.timeline_block(CID) and "nothing on record" in dl.timeline_block(CID)
    print("ok one source down")


def test_shared_child_name_is_ambiguous():
    twins = INVS + [inv(C921, "Maya Jones", "overdue", parent="Bea")]      # two families, one child name, same center
    with readers(invs=twins):
        kinds = [e["kind"] + e["status"] for e in dl.family_timeline(CID)["events"] if e["kind"] == "payment"]
    assert not any(k.endswith("overdue") for k in kinds), "ambiguous name: no invoice shown"
    with readers():
        assert any(e["status"] == "overdue" for e in dl.family_timeline(CID)["events"]), "unambiguous still shown"


def test_block_amounts_and_size():
    with readers():
        plain = dl.timeline_block(CID)
        rich = dl.timeline_block(CID, include_amounts=True)
    assert "$" not in plain and "4900" not in plain and "$49" not in plain and "$120" not in plain, plain
    assert "$49" in rich and "$120" in rich, rich
    assert plain.startswith("FAMILY TIMELINE") and "Registration fee paid" in plain and "Invoice overdue" in plain
    lines = plain.splitlines()[1:]
    stamps = [l for l in lines if l.startswith("- ")]
    assert "Invoice overdue" in stamps[0] and " draft " in stamps[-1], "oldest first (the Nov 3 due date), newest last"
    big = [m(i, "inbound", "long " * 60, 5000 - i) for i in range(40)]
    with readers(ghl=(CONTACT, big)):
        b = dl.timeline_block(CID, limit=40, include_amounts=True)
    assert len(b) <= 1200 and b.startswith("FAMILY TIMELINE"), len(b)
    print("ok block: no amounts by default, amounts on request, <= 1200 chars")


def test_amt_never_merged():
    amt = {"id": AMT_CID, "name": "Maya Jones", "tags": ["loc-1923-cecil-b-moore", "entity-amt"]}
    with readers(ghl=(amt, MSGS), drafts={}) as _, mock.patch.object(dl, "_read_fees", side_effect=AssertionError("read")):
        dl._CACHE.clear()
        t = dl.family_timeline(AMT_CID)
    assert t["errors"] == ["payments: RuntimeError"], t["errors"]
    assert not any(e["kind"] == "payment" for e in t["events"]) and t["events"], "texts still shown, no payments"
    assert all(e["site"] == "amt" for e in t["events"])
    assert dl._site({"tags": ["loc-921-n-18th", "loc-2318-cecil-b-moore"]}) is None, "two centers prove nothing"
    assert dl._site({"tags": ["loc-921-n-18th", "loc-1923-cecil-b-moore"]}) == "amt", "any AMT mark wins"
    assert C1923 not in dl._centers()
    print("ok AMT excluded")


def card(cid, name):
    return {"contactId": cid, "name": name, "opportunityId": "o" + cid}


SITES = {"atob-one": {"New Lead": [card("c1", "Maya Jones"), card("c4", "Ben Ruiz")], "Lost": [card("c9", "Gone Kid")]},
         "atob-two": {"Tour Scheduled": [card("c2", "Eli Park")]}}


def conv(cid, d, kind, ago):
    return {"contactId": cid, "lastMessageDirection": d, "lastMessageType": kind, "lastMessageDate": ms(ago)}


def digest_readers(convs=None, drafts=None, invs=None, fees=None):
    convs = convs if convs is not None else [
        conv("c1", "inbound", "TYPE_SMS", 600), conv("c4", "inbound", "TYPE_SMS", 9 * 86400),    # c4 too old
        conv("c2", "inbound", "TYPE_CALL", 600), conv("c1x", "inbound", "TYPE_SMS", 600),         # c1x: not on a board
        conv(AMT_CID, "inbound", "TYPE_SMS", 600), conv("c9", "inbound", "TYPE_SMS", 600),         # AMT + Lost: out
        conv("c4", "outbound", "TYPE_SMS", 60)]
    drafts = drafts if drafts is not None else {
        "c1": {"status": "pending", "parentName": "Ana"}, "c2": {"status": "pending", "parentName": ""},
        "c4": {"status": "sent", "parentName": "Zed"}, AMT_CID: {"status": "pending", "parentName": "Amy"}}
    invs = invs if invs is not None else [
        inv(C921, "Maya Jones", "overdue", parent="Ana"), inv(C2318, "Eli Park", "overdue", parent="Fay"),
        inv(C1923, "Amt Kid", "overdue", parent="Amy"),
        inv(C921, "Ben Ruiz", "paid", paid_at=datetime.utcfromtimestamp(NOW - 3600).isoformat() + "Z", parent="Gus"),
        inv(C921, "Old Paid", "paid", paid_at="2026-01-01T00:00:00Z", parent="Hal")]
    fees = fees if fees is not None else [
        {"status": "paid", "paidAt": int(NOW - 1800), "family": "Ivy Quinn", "center": C2318},
        {"status": "paid", "paidAt": int(NOW - 1800), "family": "Amy Mt", "center": C1923}]
    dl._CACHE.clear()
    return mock.patch.multiple(dl, _read_convs=lambda: convs, _read_drafts=lambda: drafts,
                               _read_invoices=lambda: invs, _read_fees=lambda: fees)


def test_digest_counts_and_amt():
    with mock.patch.object(slack_rooms, "site_cards", lambda site=None: (SITES, None)), digest_readers():
        both, one, two = dl.daily_digest(), dl.daily_digest("atob-one"), dl.daily_digest("atob-two")
    assert both["texts_unanswered"]["count"] == 1 and both["texts_unanswered"]["names"] == ["Maya"], both["texts_unanswered"]
    assert both["calls_unanswered"]["count"] == 1 and both["calls_unanswered"]["names"] == ["Eli"]
    assert both["drafts_waiting"]["count"] == 2 and set(both["drafts_waiting"]["names"]) == {"Ana (Maya)", "Eli"}, both["drafts_waiting"]
    assert both["payments_overdue"]["count"] == 2 and one["payments_overdue"]["count"] == 1 \
        and two["payments_overdue"]["count"] == 1, "AMT invoice never counted"
    assert "Amy" not in str(both) and "Amt Kid" not in str(both), "AMT is never merged"
    assert both["payments_received"]["count"] == 2 and one["payments_received"]["count"] == 1 \
        and two["payments_received"]["names"] == ["Ivy"], (both["payments_received"], one, two)
    assert one["texts_unanswered"]["count"] == 1 and two["texts_unanswered"]["count"] == 0
    assert both["amt_excluded"] is True and both["errors"] == [] and both["site"] is None and one["site"] == "atob-one"
    assert all(len(both[k]["names"]) <= 5 for k in dl._KEYS)
    text = dl.digest_text(both)
    assert len(text.splitlines()) <= 4 and "AMT" not in text.replace("A Mother's Touch not included", ""), text
    assert "Overdue: 2" in text and "Drafts waiting for your tap: 2" in text and "Needs you: tap the 2 drafts" in text, text
    print("ok digest counts, sites split, AMT excluded")


def test_digest_text_cap_and_edges():
    many = {k: {"count": 9, "names": ["A", "B", "C", "D", "E"]} for k in dl._KEYS}
    t = dl.digest_text({"site": "atob-one", "errors": ["fees: OSError", "texts: OSError"], **many})
    assert len(t.splitlines()) <= 4 and "Could not read: fees, texts" in t and t.startswith("921:"), t
    quiet = {k: {"count": 0, "names": []} for k in dl._KEYS}
    t = dl.digest_text({"site": None, "errors": [], **quiet})
    assert len(t.splitlines()) <= 4 and "Nothing needs you tonight" in t and "not included" in t, t
    assert "skipped" in dl.digest_text({"unread": True})
    with mock.patch.object(slack_rooms, "site_cards", lambda site=None: (None, "board never read")):
        d = dl.daily_digest()
    assert d["unread"] and d["errors"] and d["drafts_waiting"]["count"] == 0
    with mock.patch.object(slack_rooms, "site_cards", lambda site=None: (SITES, None)), digest_readers():
        with mock.patch.object(dl, "_read_invoices", side_effect=OSError("db")):
            dl._CACHE.clear()
            d = dl.daily_digest()
    assert d["errors"] == ["invoices: OSError"] and d["drafts_waiting"]["count"] == 2, "one source down, rest intact"
    print("ok digest text <= 4 lines, edges")


def test_nightly_tick():
    night = datetime(2026, 11, 12, 21, 30, tzinfo=__import__("zoneinfo").ZoneInfo("America/New_York")).timestamp()
    store, sent = {}, []
    quiet = {k: {"count": 0, "names": []} for k in dl._KEYS}
    busy = dict(quiet, drafts_waiting={"count": 1, "names": ["Ana"]})
    digests = {None: dict(busy, site=None, errors=[]), "atob-one": dict(busy, site="atob-one", errors=[]),
               "atob-two": dict(quiet, site="atob-two", errors=[])}
    chans = {"daycare": "CMAIN", "daycare-atob-one": "CONE", "daycare-atob-two": "CTWO"}
    patches = [mock.patch.object(slack_briefs.slack_io, "mode", lambda: "slack"),
               mock.patch.object(slack_briefs.slack_io, "_read", lambda name: dict(store)),
               mock.patch.object(slack_briefs.slack_io, "_write", lambda name, d: store.update(d) or True),
               mock.patch.object(slack_briefs.slack_io, "chat_for", lambda b: chans.get(b)),
               mock.patch.object(slack_briefs.slack_io, "topic_channel", lambda k: chans.get(k)),
               mock.patch.object(slack_briefs.slack_io, "send", lambda text, channel=None, **kw: sent.append(channel) or True),
               mock.patch.object(dl, "daily_digest", lambda site=None: digests[site])]
    for p in patches:
        p.start()
    try:
        assert slack_briefs.ledger_tick(night - 4 * 3600) == 0, "before 9 PM: nothing"
        assert slack_briefs.ledger_tick(night) == 2 and sent == ["CMAIN", "CONE"], sent    # quiet site room skipped
        assert slack_briefs.ledger_tick(night + 600) == 0, "once a night"
        with mock.patch.dict(os.environ, {"FORGE_LEDGER_DIGEST": "0"}):
            store.clear()
            assert slack_briefs.ledger_tick(night) == 0, "switch off"
        store.clear()
        digests[None] = {"unread": True}
        assert slack_briefs.ledger_tick(night) == 0 and not store.get("done"), "unread board: retry later"
    finally:
        for p in reversed(patches):
            p.stop()
    print("ok nightly tick: once, quiet rooms skipped, switch, unread retry")


if __name__ == "__main__":
    test_normalize_and_order()
    test_one_source_down()
    test_block_amounts_and_size()
    test_shared_child_name_is_ambiguous()
    test_amt_never_merged()
    test_digest_counts_and_amt()
    test_digest_text_cap_and_edges()
    test_nightly_tick()
    print("test_daycare_ledger: all passed")
