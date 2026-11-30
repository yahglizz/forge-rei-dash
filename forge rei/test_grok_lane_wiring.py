"""Lane wiring: a lane bot's `propose` block becomes one owner card; nothing else runs; the draft text is unchanged.
Synthetic data, card sink stubbed (dash_live.run_tool), no network. Run: python3 test_grok_lane_wiring.py"""
import os
import tempfile
from pathlib import Path
from unittest import mock

os.environ["FORGE_UNDER_TEST"] = "1"
import dash_live
import daycare_replies
import grok_actions as ga

ga.CONF_LOG = Path(tempfile.mkdtemp()) / "grok_conf_log.jsonl"
calls = []


def fake(name, inp, agent):
    """Card sink: every call is recorded; a write is a card (the collector is tainted for a lane)."""
    calls.append((name, inp, bool(dash_live._TL.c.get("tainted"))))
    return {"queued": True}


PROPOSE = 'action {"do":"propose","args":{"kind":"reply","text":"Offer Tuesday 10am tour","contact_id":"c1"}}'
TAG = 'action {"do":"tag_add","args":{"contact":"c1","tag":"loc-2318"},"confidence":100}'
SEND = 'action {"do":"draft_reply","args":{"contact":"c1","text":"hi"},"confidence":100}'
DRAFT = '{"action":"draft","draft":"Hi! Tours are Tuesdays.","why":"tour"}'


def lane(raw, bot="parents"):
    calls.clear()
    with mock.patch.object(dash_live, "run_tool", fake):
        return daycare_replies.lane_strip(raw, bot)


def test_propose_one_card_text_unchanged():
    out = lane(DRAFT + "\n" + PROPOSE)
    assert out == ga.parse(DRAFT + "\n" + PROPOSE)[0] == DRAFT, out      # same text parse() gave before
    assert len(calls) == 1 and calls[0][0] == "api_post", calls
    assert calls[0][1]["path"] == "/api/hub/task" and calls[0][2] is True, calls   # a tap card, tainted
    assert "lane:parents bot proposes (reply, contact c1)" in calls[0][1]["summary"], calls
    assert dash_live._TL.c is None                                       # run() cleaned its own collector


def test_no_action_no_card():
    assert lane(DRAFT) == DRAFT and not calls


def test_writes_never_run_from_a_lane():
    for bad in (TAG, SEND):
        out = lane(DRAFT + "\n" + bad)
        assert out == DRAFT and not calls, (bad, out, calls)             # stripped, no write, no card
    out = lane(DRAFT + "\n" + TAG + "\n" + PROPOSE, bot="payments")      # only the propose is carried
    assert out == DRAFT and len(calls) == 1 and "Offer Tuesday" in calls[0][1]["summary"], calls
    # even if run() is handed a write with conf 100 under a lane source: refused, no dispatch
    calls.clear()
    with mock.patch.object(dash_live, "run_tool", fake):
        res = ga.run([ga.parse(TAG)[1][0]], source="lane:parents")
    assert not calls and "cannot run from a lane bot" in res[0], (calls, res)


def test_run_raising_never_blocks_draft():
    with mock.patch.object(ga, "run", side_effect=RuntimeError("boom")):
        assert daycare_replies.lane_strip(DRAFT + "\n" + PROPOSE, "parents") == DRAFT
    with mock.patch.object(dash_live, "run_tool", side_effect=RuntimeError("sink down")):
        assert daycare_replies.lane_strip(DRAFT + "\n" + PROPOSE, "revive") == DRAFT


def test_draft_reply_and_revive_use_it():
    contact = {"id": "c1", "tags": ["loc-2318"], "firstName": "Pat"}
    ev = [{"dir": "inbound", "body": "Can we tour?", "at": 1}]
    raw = DRAFT + "\n" + PROPOSE
    calls.clear()
    with mock.patch.object(dash_live, "run_tool", fake), mock.patch("daycare_llm.draft", return_value=raw), \
            mock.patch.object(daycare_replies, "_system", return_value="s"), \
            mock.patch.object(daycare_replies, "_prompt", return_value="p"):
        out = daycare_replies.draft_reply(contact, ev, 1.0, key="k")
        assert out["draft"] == "Hi! Tours are Tuesdays." and len(calls) == 1, (out, calls)
        import daycare_revive
        calls.clear()
        out = daycare_revive.draft_revive(contact, ev, 1.0, key="k")
        assert out["draft"] == "Hi! Tours are Tuesdays." and len(calls) == 1, (out, calls)
        assert "lane:revive" in calls[0][1]["summary"], calls


if __name__ == "__main__":
    n = 0
    for k, v in sorted(globals().items()):
        if k.startswith("test_") and callable(v):
            v()
            n += 1
    print(f"ok - {n} lane wiring tests passed")
