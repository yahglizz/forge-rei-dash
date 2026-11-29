"""Self-check for build_grok_pack: sources exist, the core stays short and safe, lane files
exist, and --check passes after generation. No network. Run: python3 test_grok_pack.py"""
import re
import subprocess
import sys
from pathlib import Path

import build_grok_pack as b

HERE = Path(__file__).resolve().parent
LANES = ["parents", "payments", "revive", "brief", "ads"]


def test_sources():
    for p in b.SOURCES:
        assert p.is_file(), f"missing source {p}"
    print(f"ok   {len(b.SOURCES)} source paths exist (master info: {b.master_path() or 'Unknown, pack says so'})")


def test_core():
    pack = b.build()
    core = pack["ATOB-BOT.md"]
    n = core.count("\n")
    assert n <= 170, n
    for s in ["Unknown", "Mother's Touch", "Needs you:", "Done:", "draft_reply", "FAMILY TIMELINE", "KNOWLEDGE"]:
        assert s in core, s
    assert "|---" not in core, "no markdown tables"
    assert core.index("## Who you are") < core.index("## How you answer") < core.index("## Hard rules") \
        < core.index("## Evidence discipline") < core.index("## Where to look") < core.index("## Action format")
    print(f"ok   core {n} lines, sections in order, no tables")


def test_no_stop_instruction():
    for name, text in b.build().items():
        for line in text.splitlines():
            if re.search(r"\bSTOP\b", line):
                assert re.search(r"\bNever\b", line), f"{name}: STOP outside a NEVER rule: {line}"
                assert not re.search(r"(?i)\b(add|end with|include|append|write)\b[^.]*Reply STOP", line.replace("Never write", "")), line
    print("ok   STOP appears only inside NEVER rules")


def test_lanes_and_check():
    pack = b.build()
    assert set(pack) == {"ATOB-BOT.md"} | {f"ATOB-BOT-{l}.md" for l in LANES}
    for l in LANES:
        assert pack[f"ATOB-BOT-{l}.md"].count("You follow ATOB-BOT.md"), l
    subprocess.run([sys.executable, str(HERE / "build_grok_pack.py")], check=True, capture_output=True)
    for n in pack:
        assert (b.OUT / n).is_file(), n
    r = subprocess.run([sys.executable, str(HERE / "build_grok_pack.py"), "--check"], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout
    print("ok   5 lane files exist, --check passes")


if __name__ == "__main__":
    test_sources()
    test_core()
    test_no_stop_instruction()
    test_lanes_and_check()
    print("grok_pack: all OK")
