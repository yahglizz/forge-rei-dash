#!/usr/bin/env python3
"""Offline self-check for grokbot_e2e.py."""
import contextlib
import io
import json
import os
import tempfile
import time
from pathlib import Path

import grokbot_e2e as e2e


class Response:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return self.payload


def fake_get(payload):
    def get(url, timeout):
        assert url == "http://fake/api/grokbot/status" and timeout == 8
        return Response(payload)
    return get


def capture(payload, shadow, bots):
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = e2e.run("http://fake", get=fake_get(payload), shadow_file=shadow, bots_file=bots)
    return code, output.getvalue()


with tempfile.TemporaryDirectory() as temp:
    temp = Path(temp)
    shadow, bots = temp / "shadow.jsonl", temp / "bots.json"
    shadow.write_text(json.dumps({"ts": time.time(), "grok_text": "private parent text", "claude_text": "draft"}) + "\n")
    bots.write_text(json.dumps({name: "https://example.test" for name in e2e.REQUIRED_BOTS}))
    healthy = {"grok": {"ok": True}, "stripe": {"atob": True, "amt": True},
               "ghl": True, "slack": True, "claude": True}
    code, output = capture(healthy, shadow, bots)
    assert code == 0, output
    assert "ok status JSON" in output and "ok Grok" in output and "ok Stripe ATOB" in output
    assert "ok Stripe AMT" in output and "ok GHL" in output and "ok Slack" in output and "ok Claude" in output
    assert "ok shadow log: 1 rows; 1 last 24h; latest lengths Grok=19 Claude=5" in output, output
    assert "six keys present" in output and "Kill test (instructions only)" in output
    assert "private parent text" not in output
    print("ok healthy status, private text hidden, shadow counts and lengths reported")

    for status in (dict(healthy, claude=None), dict(healthy, fallback="none", claude=False)):
        code, output = capture(status, shadow, bots)
        assert code == 0 and "WARN Claude: not used (fallback none)" in output, output
        assert "expect paused replies" in output, output
    print("ok Claude unused warns and passes for null and fallback none")

    broken = dict(healthy, ghl=False, grok={"ok": False})
    bots.write_text("{}")
    code, output = capture(broken, shadow, bots)
    assert code == 1, output
    assert "FAIL Grok" in output and "FAIL GHL" in output and "FAIL bot config" in output
    print("ok failed status and missing bot keys return exit 1")

    code, output = capture(healthy, temp / "missing.jsonl", bots)
    assert code == 1 and "FAIL shadow log" in output, output
    print("ok missing shadow file returns exit 1")

os.environ["FORGE_DAYCARE_LLM"] = "claude"
print("OK — grokbot e2e")
