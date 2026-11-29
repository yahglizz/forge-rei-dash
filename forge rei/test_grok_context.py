"""Self-check for grok_context.context_block: headers, size cap, sources fail soft, no amounts,
names only from the discussed contact's timeline. No network. Run: python3 test_grok_context.py"""
import os
from unittest import mock

os.environ["FORGE_UNDER_TEST"] = "1"
import grok_context as gc

KNOW = {"ok": True, "notes": [{"ts": "1", "text": "2318 tours convert best on Saturdays"}] * 20}
BRAIN = {"results": [{"title": "Tours", "snippet": "Saturday slots fill first"}]}


def test_all_sources():
    seen = {}

    def tl(cid, limit=10, include_amounts=False):
        seen.update(cid=cid, amounts=include_amounts)
        return "FAMILY TIMELINE (oldest to newest)\n- Mon sms parent: hi from Dana\n- Tue payment [paid]: invoice"
    with mock.patch("slack_knowledge.read", return_value=KNOW), mock.patch("brain_io.search", return_value=BRAIN), \
            mock.patch("daycare_ledger.timeline_block", tl):
        out = gc.context_block("saturday tours", "c42")
    assert out.startswith("KNOWLEDGE:") and "\nFAMILY TIMELINE:" in out, out
    assert "brain Tours" in out and "Dana" in out and "$" not in out
    assert seen == {"cid": "c42", "amounts": False}
    assert len(out) <= gc.MAX_CHARS
    print("ok context: KNOWLEDGE + FAMILY TIMELINE headers, status only, capped")


def test_fail_soft_and_no_contact():
    boom = mock.Mock(side_effect=RuntimeError("down"))
    with mock.patch("slack_knowledge.read", boom), mock.patch("brain_io.search", boom), \
            mock.patch("daycare_ledger.timeline_block", boom):
        assert gc.context_block("x", "c1") == ""
    with mock.patch("slack_knowledge.read", return_value=KNOW), mock.patch("brain_io.search", boom), \
            mock.patch("daycare_ledger.timeline_block") as t:
        out = gc.context_block("x", None)
    assert out.startswith("KNOWLEDGE:") and "FAMILY TIMELINE" not in out and not t.called
    print("ok context: every source fails soft; no contact = no timeline, no names")


if __name__ == "__main__":
    test_all_sources()
    test_fail_soft_and_no_contact()
