"""Self-check for caveman.employee_block / receipt / cap_reply, plus a re-run of every other
caveman-related test. No network. Run: python3 test_caveman_employee.py"""
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import caveman

HERE = Path(__file__).resolve().parent


def test_block():
    with mock.patch.dict(os.environ, {"FORGE_CAVEMAN": "1"}):
        b = caveman.employee_block()
        assert "Done:" in b and "Needs you:" in b and "Not done:" in b
        assert caveman.EMPLOYEE_EXAMPLE in b
    with mock.patch.dict(os.environ, {"FORGE_CAVEMAN": "0"}):
        assert caveman.employee_block() == ""
    print("ok   employee_block present / off with FORGE_CAVEMAN=0")


def test_receipt():
    r = caveman.receipt(done="tagged 4 families loc-2318", result="https://x.test/a", needs="1 tap")
    assert r.splitlines() == ["Done: tagged 4 families loc-2318.", "Result: https://x.test/a.", "Needs you: 1 tap."]
    assert caveman.receipt(done="tagged 4") == "Done: tagged 4.\nNeeds you: nothing."
    f = caveman.receipt(failed="GHL said 401.", fix="re-login")
    assert f == "Not done: GHL said 401. Fix: re-login." and "\n" not in f
    assert caveman.receipt(failed="boom").endswith("Fix: check logs.")
    messy = caveman.receipt(done="line one\n\n  line   two " + "word " * 80, result="r", needs="n")
    assert len(messy.splitlines()) <= 3 and all(len(x) <= 160 for x in messy.splitlines())
    assert not caveman.receipt(failed="x " * 200).count("\n")
    print("ok   receipt shapes, <=3 lines, <=160 chars per line")


def test_cap_reply():
    assert caveman.cap_reply("short", 600) == "short"
    t = "One sentence here. Two sentence here. Three sentence here."
    assert caveman.cap_reply(t, 40) == "One sentence here. Two sentence here."
    assert caveman.cap_reply("a b\nc d e f g h i j", 6) == "a b"
    w = caveman.cap_reply("alpha beta gamma delta", 12)
    assert w == "alpha beta" and "..." not in w
    big = ("Sentence number one is here. " * 40)
    out = caveman.cap_reply(big)
    assert len(out) <= 600 and out.endswith(".")
    print("ok   cap_reply cuts at sentence/line/word, never mid-word")


def test_existing_caveman_tests():
    me = Path(__file__).name
    files = sorted(p for p in HERE.glob("test_*.py") if p.name != me and "caveman" in p.read_text(errors="ignore"))
    assert files, "no other caveman tests found"
    for p in files:
        r = subprocess.run([sys.executable, str(p)], cwd=HERE, capture_output=True, text=True, timeout=300)
        assert r.returncode == 0, f"{p.name} failed:\n{r.stdout[-400:]}{r.stderr[-400:]}"
        print(f"ok   {p.name} still passes")


if __name__ == "__main__":
    test_block()
    test_receipt()
    test_cap_reply()
    test_existing_caveman_tests()
    print("caveman_employee: all OK")
