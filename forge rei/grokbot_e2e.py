#!/usr/bin/env python3
"""Read-only shadow-mode smoke check for the daycare Grokbot stack."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from urllib.request import urlopen

HERE = Path(__file__).resolve().parent
SHADOW_FILE = HERE / "marcus_state" / "daycare_llm_shadow.jsonl"
BOTS_FILE = HERE / "marcus_state" / "grok_bots.json"
REQUIRED_BOTS = ("parents", "payments", "revive", "brief", "ads", "owner")


def _ok(name: str, passed: bool, detail: str = "") -> bool:
    print(("ok " if passed else "FAIL ") + name + (f": {detail}" if detail else ""))
    return passed


def _status(base: str, get=urlopen):
    with get(base.rstrip("/") + "/api/grokbot/status", timeout=8) as response:
        return json.loads(response.read().decode("utf-8"))


def run(base: str, *, get=urlopen, shadow_file=SHADOW_FILE, bots_file=BOTS_FILE) -> int:
    failed = False
    try:
        status = _status(base, get)
        if not isinstance(status, dict):
            raise ValueError("response must be a JSON object")
        failed |= not _ok("status JSON", True)
    except Exception as exc:  # noqa: BLE001 — keep output short and never dump response data
        failed |= not _ok("status JSON", False, type(exc).__name__)
        status = {}

    claude_unused = status.get("fallback") == "none" or ("claude" in status and status["claude"] is None)
    checks = (
        ("Grok", isinstance(status.get("grok"), dict) and status["grok"].get("ok") is True),
        ("Stripe ATOB", isinstance(status.get("stripe"), dict) and status["stripe"].get("atob") is True),
        ("Stripe AMT", isinstance(status.get("stripe"), dict) and status["stripe"].get("amt") is True),
        ("GHL", None if status.get("ghl") is None and status else status.get("ghl") is True),
        ("Slack", None if status.get("slack") is None and status else status.get("slack") is True),
        ("Claude", status.get("claude") is True),
    )
    for name, passed in checks:
        if name == "Claude" and claude_unused:
            print("WARN Claude: not used (fallback none)")
            continue
        if passed is None:   # status says null = not checked, not broken
            print(f"WARN {name}: not checked")
            continue
        failed |= not _ok(name, passed)

    mode = ""
    try:
        sys.path.insert(0, str(HERE))
        import daycare_llm
        mode = daycare_llm.mode()
        print(f"mode {mode}")
        if mode == "claude":
            print("WARN mode is claude; shadow checks require FORGE_DAYCARE_LLM=shadow")
    except Exception as exc:  # noqa: BLE001
        failed |= not _ok("daycare_llm mode", False, type(exc).__name__)

    try:
        rows = []
        with open(shadow_file, encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    rows.append(json.loads(line))
        cutoff = time.time() - 86400
        recent = sum(1 for row in rows if float(row.get("ts", 0)) >= cutoff)
        latest = rows[-1] if rows else {}
        grok_len = len(latest.get("grok_text") or "")
        claude_len = len(latest.get("claude_text") or "")
        failed |= not _ok("shadow log", True,
                          f"{len(rows)} rows; {recent} last 24h; latest lengths Grok={grok_len} Claude={claude_len}")
    except Exception as exc:  # noqa: BLE001
        if mode == "grok":   # the shadow compare only exists while Claude still answers
            print("WARN shadow log: not used in grok mode")
        else:
            failed |= not _ok("shadow log", False, type(exc).__name__)

    try:
        with open(bots_file, encoding="utf-8") as f:
            bots = json.load(f)
        missing = [name for name in REQUIRED_BOTS if not isinstance(bots, dict) or name not in bots]
        failed |= not _ok("bot config", not missing, "missing required keys" if missing else "six keys present")
    except Exception as exc:  # noqa: BLE001
        failed |= not _ok("bot config", False, type(exc).__name__)

    expected = "paused replies" if claude_unused else "Claude draft"
    print(f"Kill test (instructions only): log Grok out; expect {expected} and one Slack alert.")
    return 1 if failed else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default=os.environ.get("FORGE_BASE", "http://127.0.0.1:7799"))
    args = parser.parse_args(argv)
    return run(args.base)


if __name__ == "__main__":
    raise SystemExit(main())
