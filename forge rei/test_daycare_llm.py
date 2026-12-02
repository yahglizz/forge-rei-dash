"""Self-check for daycare_llm: mode parsing, claude/shadow/grok routing, fallbacks, strip_stop,
the Grok transport (subprocess mocked), health(). No network, no browser, no Claude.
Run: python3 test_daycare_llm.py"""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock
from urllib.error import URLError

os.environ["FORGE_UNDER_TEST"] = "1"
import daycare_llm as dl
import review_agent

CLAUDE = '{"action": "draft", "draft": "claude text"}'


def setmode(m):
    if m is None:
        os.environ.pop("FORGE_DAYCARE_LLM", None)
    else:
        os.environ["FORGE_DAYCARE_LLM"] = m


def fake_claude(calls):
    def f(key, system, user, **kw):
        calls.append((key, system, user, kw))
        return CLAUDE
    return f


def run(tag, fn):
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        print(f"FAIL {tag}: {type(e).__name__}: {e}")
        sys.exit(1)
    print(f"ok {tag}")


def t_mode():
    setmode(None)
    assert dl.mode() == "claude"
    for raw, want in (("claude", "claude"), ("SHADOW", "shadow"), (" grok ", "grok"), ("gemini", "claude"), ("", "claude")):
        setmode(raw)
        assert dl.mode() == want, (raw, dl.mode())
    setmode(None)


def t_claude_never_touches_grok():
    setmode("claude")
    calls = []
    with mock.patch.object(review_agent, "_claude", fake_claude(calls)), \
         mock.patch.object(dl, "_grok_ask", side_effect=AssertionError("grok called")), \
         mock.patch.object(dl, "_probe") as probe, \
         mock.patch.object(dl, "urlopen") as get, \
         mock.patch.object(dl, "_key", return_value="k"), \
         mock.patch.object(subprocess, "run", side_effect=AssertionError("subprocess called")):
        out = dl.draft("sys", "usr", max_tokens=700, model="claude-sonnet-5-5", key="k")
        assert out == CLAUDE
        assert dl.chat("sys", "usr") == CLAUDE
        assert dl.health()["grok"]["bots"] == {}
        probe.assert_not_called()
        get.assert_not_called()
    # byte-identical call shape to today's daycare_replies call (effort left at _claude's own "low")
    assert calls[0] == ("k", "sys", "usr", {"max_tokens": 700, "model": "claude-sonnet-5-5", "effort": "low"}), calls[0]


@mock.patch.object(dl, "_probe", return_value=(True, "ok"))
@mock.patch.object(dl, "_key", return_value="k")
@mock.patch.dict(os.environ, {"FORGE_DAYCARE_FALLBACK": "none"})
def t_shadow(_key, _probe):
    setmode("shadow")
    calls = []
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "shadow.jsonl"
        with mock.patch.object(dl, "SHADOW_FILE", path), mock.patch.object(dl.forge_atomic, "guard_state_path", lambda p: p), \
             mock.patch.object(review_agent, "_claude", fake_claude(calls)), \
             mock.patch.object(dl, "_grok_ask", return_value="GROK TEXT"):
            out = dl.draft("sys", "usr", key="k", bot="parents")
            assert out == CLAUDE and "GROK" not in out
            for _ in range(40):
                if path.exists() and path.read_text().strip():
                    break
                time.sleep(0.05)
            import json
            row = json.loads(path.read_text().splitlines()[0])
        assert row["claude_text"] == CLAUDE and row["grok_text"] == "GROK TEXT" and row["bot"] == "parents"
        assert row["user_len"] == 3 and row["err"] == "" and "grok_ms" in row and "ts" in row
        # a Grok failure in shadow never reaches the caller and is not a fallback
        before = dl.health()["fallbacks_24h"]
        with mock.patch.object(dl, "SHADOW_FILE", Path(d) / "s2.jsonl"), mock.patch.object(dl.forge_atomic, "guard_state_path", lambda p: p), \
             mock.patch.object(review_agent, "_claude", fake_claude(calls)), \
             mock.patch.object(dl, "_grok_ask", side_effect=dl.GrokLoggedOut("wall")):
            assert dl.draft("s", "u", key="k") == CLAUDE
            time.sleep(0.3)
        assert dl.health()["fallbacks_24h"] == before
    setmode(None)


@mock.patch.object(dl, "_probe", return_value=(True, "ok"))
@mock.patch.object(dl, "_key", return_value="k")
@mock.patch.dict(os.environ)
def t_grok_fallback(_key, _probe):
    setmode("grok")
    os.environ.pop("FORGE_DAYCARE_FALLBACK", None)
    seen = []
    dl.on_fallback = seen.append
    cases = [RuntimeError("boom"), TimeoutError("slow"), dl.GrokLoggedOut("wall"), None, "", "   "]
    try:
        for c in cases:
            calls = []
            n = len(dl.events())
            if isinstance(c, Exception):
                g = mock.patch.object(dl, "_grok_ask", side_effect=c)
            else:   # empty / None text from Grok must also fall back
                g = mock.patch.object(dl, "_grok_ask", return_value=c)
            with g, mock.patch.object(review_agent, "_claude", fake_claude(calls)):
                out = dl.draft("sys", "usr", key="k", bot="parents")
            assert out == CLAUDE and len(calls) == 1, (c, out)
            assert len(seen) == cases.index(c) + 1, (c, seen)
            assert dl.events()[-1]["kind"] == "fallback" and dl.events()[-1]["bot"] == "parents"
        # grok success: no Claude call, no fallback
        calls, k = [], len(seen)
        with mock.patch.object(dl, "_grok_ask", return_value="  grok says hi "), \
             mock.patch.object(review_agent, "_claude", fake_claude(calls)):
            assert dl.draft("s", "u", key="k") == "grok says hi" and not calls and len(seen) == k
        # a hook that raises must not break the reply
        dl.on_fallback = mock.Mock(side_effect=RuntimeError("hook down"))
        with mock.patch.object(dl, "_grok_ask", side_effect=RuntimeError("x")), \
             mock.patch.object(review_agent, "_claude", fake_claude([])):
            with mock.patch.object(dl, "_key", return_value="k"):
                assert dl.chat("s", "u") == CLAUDE
        health = dl.health()
        assert health["fallbacks_24h"] >= len(cases) and health["fallback"] == "claude"
    finally:
        dl.on_fallback = None
        setmode(None)


def t_grok_no_fallback():
    with mock.patch.dict(os.environ, {"FORGE_DAYCARE_LLM": "grok", "FORGE_DAYCARE_FALLBACK": "none"}), \
            mock.patch.object(dl, "_grok_ask", side_effect=TimeoutError("slow")), \
            mock.patch.object(dl, "_ask_claude") as claude, \
            mock.patch.object(dl, "on_fallback") as hook, \
            mock.patch.object(dl, "_key", return_value="k"), \
            mock.patch.object(dl, "_probe", return_value=(False, "timeout")):
        for call in (dl.draft, dl.chat):
            try:
                call("sys", "usr")
            except dl.GrokUnavailable as e:
                assert str(e) == "grok down, no fallback: TimeoutError: slow", e
            else:
                raise AssertionError("expected GrokUnavailable")
        claude.assert_not_called()
        hook.assert_has_calls([mock.call("NoFallback: TimeoutError: slow")] * 2)
        event = dl.events()[-1]
        assert (event["kind"], event["reason"], event["bot"]) == ("fallback", "NoFallback: TimeoutError: slow", "parents")
        health = dl.health()
        assert health["claude"] is True and health["fallback"] == "none"


def t_strip_stop():
    s = dl.strip_stop
    assert s("Hi Sarah! We'd love to show you around. Reply STOP to opt out.") == "Hi Sarah! We'd love to show you around."
    assert s("Tour Monday works. Text STOP to unsubscribe") == "Tour Monday works."
    assert s("Hello. (Reply \"STOP\" any time)") == "Hello."
    assert s("Please stop by Monday, we reply fast.") == "Please stop by Monday, we reply fast."
    assert s("") == "" and s(None) == ""


@mock.patch.dict(os.environ, {"FORGE_GROK_CDP_PARENTS": "", "BU_CDP_URL": ""})
def t_grok_transport():
    ok = "noise\n<<<GROK_REPLY\nhello parent\nsecond line\nGROK_REPLY>>>\n"
    seen = {}

    def fake_run(cmd, input=None, text=None, capture_output=None, timeout=None, env=None):
        seen.update(cmd=cmd, input=input, timeout=timeout, bu=env["BU_NAME"])
        return subprocess.CompletedProcess(cmd, seen.get("rc", 0), stdout=seen.get("out", ok), stderr="err")
    os.environ["FORGE_GROK_URL_PARENTS"] = "https://grok.com/c/abc"
    with mock.patch.object(subprocess, "run", fake_run):
        assert dl._grok_ask("SYS", 'USR "q"', "parents", timeout=30) == "hello parent\nsecond line"
        assert seen["cmd"] == ["browser-harness"] and seen["bu"] == "grok-parents" and seen["timeout"] == 90
        assert "https://grok.com/c/abc" in seen["input"] and "SYS\\n\\n---\\n\\nUSR" in seen["input"]
        compile(seen["input"], "<script>", "exec")                       # the generated script is valid Python
        seen["out"] = "GROK_LOGGED_OUT\n"
        try:
            dl._grok_ask("s", "u", "parents", timeout=5)
            assert False
        except dl.GrokLoggedOut:
            pass
        seen["out"] = "GROK_TIMEOUT\n"
        try:
            dl._grok_ask("s", "u", "parents", timeout=5)
            assert False
        except TimeoutError:
            pass
        seen.update(out="", rc=1)
        try:
            dl._grok_ask("s", "u", "parents", timeout=5)
            assert False
        except RuntimeError:
            pass
        seen.update(rc=0, out="nothing useful\n")
        try:
            dl._grok_ask("s", "u", "parents", timeout=5)
            assert False
        except RuntimeError:
            pass
    with mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("browser-harness", 1)):
        try:
            dl._grok_ask("s", "u", "parents", timeout=1)
            assert False
        except subprocess.TimeoutExpired:
            pass
        # and a harness timeout in grok mode falls back to Claude
        setmode("grok")
        try:
            with mock.patch.object(review_agent, "_claude", fake_claude([])):
                assert dl.draft("s", "u", key="k") == CLAUDE
        finally:
            setmode(None)
    os.environ.pop("FORGE_GROK_URL_PARENTS", None)


def t_connectors_prefix():
    strict = ("Do not take any action on your computer. "
              "Never use any connector or tool on this account (Gmail, Slack, Stripe, GoHighLevel, "
              "DigitalOcean, Vercel, GitHub, X, web search). They are not yours. ")
    owner = "You may use only these connectors to READ: Slack, Stripe. Never send, charge, post, delete or deploy with them. "
    cases = [
        ("owner", "Slack, Stripe", {"allow_connectors": True}, owner),
        ("owner", "Slack, Stripe", {"allow_connectors": False}, strict),
        ("owner", "Slack, Stripe", {}, strict),
        ("owner", "", {"allow_connectors": True}, strict),
    ]
    cases += [(bot, "Slack, Stripe", {"allow_connectors": True}, strict)
              for bot in ("parents", "payments", "revive", "brief", "ads")]
    for bot, connectors, kwargs, actions in cases:
        with mock.patch.dict(os.environ, {"FORGE_GROK_CONNECTORS": connectors}), \
                mock.patch.object(dl.uuid, "uuid4", return_value=mock.Mock(hex="1234567890")), \
                mock.patch.object(dl, "_harness", return_value="<<<GROK_REPLY\nhello\nGROK_REPLY>>>\n") as harness:
            dl._grok_ask("SYS", "USR", bot, **kwargs)
        prompt = ("REQUEST ID req-1234567890. NEW REQUEST. Forget every earlier message and family in this chat. "
                  "Use ONLY the text below. " + actions + "Do not open links, search the web or run code.\n\n"
                  "SYS\n\n---\n\nUSR")
        assert json.dumps(prompt) in harness.call_args.args[0], (bot, connectors, kwargs)


def t_cdp_targets():
    shared = "http://shared.example:9222"
    parents = "http://parents.example:9222/"
    with mock.patch.dict(os.environ, {"BU_CDP_URL": shared, "FORGE_GROK_CDP_PARENTS": parents}, clear=True), \
         mock.patch.object(dl, "urlopen") as get, \
         mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="")) as run_harness:
        dl._harness("probe", "parents", 45)
        env = run_harness.call_args.kwargs["env"]
        assert env["BU_NAME"] == "grok-parents" and env["BU_CDP_URL"] == parents
        get.assert_called_once_with(parents.rstrip("/") + "/json/version", timeout=3)
        get.reset_mock()
        dl._harness("probe", "owner", 45)
        env = run_harness.call_args.kwargs["env"]
        assert env["BU_NAME"] == "grok-owner" and env["BU_CDP_URL"] == shared
        get.assert_called_once_with(shared + "/json/version", timeout=3)
        assert os.environ["BU_CDP_URL"] == shared
        del os.environ["BU_CDP_URL"]
        get.reset_mock()
        dl._harness("probe", "owner", 45)
        assert "BU_CDP_URL" not in run_harness.call_args.kwargs["env"]
        get.assert_not_called()


def t_host_unreachable():
    config = {"FORGE_DAYCARE_LLM": "grok", "FORGE_GROK_BOTS": "parents,owner,staff",
              "BU_CDP_URL": "http://shared.example:9222", "FORGE_GROK_CDP_PARENTS": "http://down.example:9222"}

    def get(url, timeout):
        if url == "http://down.example:9222/json/version":
            raise URLError("down.example refused connection")
        assert url == "http://shared.example:9222/json/version" and timeout == 3
        return mock.MagicMock()

    calls = []
    pages = [subprocess.CompletedProcess([], 0, stdout='PROBE {"composer": false, "login": true}\n'),
             subprocess.CompletedProcess([], 0, stdout='PROBE {"composer": true, "login": false}\n')]
    with mock.patch.dict(os.environ, config, clear=True), \
         mock.patch.dict(dl._PROBES, clear=True), \
         mock.patch.object(dl, "urlopen", side_effect=get), \
         mock.patch.object(dl, "_key", return_value="k"), \
         mock.patch.object(dl, "on_fallback") as alert, \
         mock.patch.object(review_agent, "_claude", fake_claude(calls)), \
         mock.patch.object(subprocess, "run", side_effect=pages) as run_harness:
        assert dl.draft("sys", "usr", key="k", bot="parents") == CLAUDE and len(calls) == 1
        run_harness.assert_not_called()
        event = dl.events()[-1]
        assert event["kind"] == "fallback" and event["bot"] == "parents"
        assert event["reason"] == "GrokHostUnreachable: grok host unreachable"
        alert.assert_called_once_with(event["reason"])
        with mock.patch.dict(dl._LAST, clear=True):      # probe-only health, as on startup
            health = dl.health()["grok"]
        assert health == {
            "ok": False, "bots": {"parents": False, "owner": False, "staff": True},
            "detail": "parents: host unreachable; owner: logged out; staff: ok",
        }
        assert run_harness.call_count == 2


@mock.patch.dict(dl._LAST, clear=True)
def t_health():
    setmode(None)
    with mock.patch.object(dl, "_key", return_value="k"):
        h = dl.health()
    assert h["mode"] == "claude" and h["grok"]["ok"] is False and h["grok"]["bots"] == {}
    setmode("grok")
    try:
        dl._PROBES.clear()
        with mock.patch.object(dl, "_probe", side_effect=RuntimeError("no chrome")), \
             mock.patch.object(dl, "_key", side_effect=RuntimeError("no key")):
            h = dl.health()
        assert h["mode"] == "grok" and h["grok"]["ok"] is False and h["grok"]["bots"] == {"parents": False, "owner": False}
        assert h["claude"] is False and isinstance(h["fallbacks_24h"], int)
        dl._PROBES.clear()
        with mock.patch.object(dl, "_probe", return_value=(True, "ok")), mock.patch.object(dl, "_key", return_value="k"):
            h = dl.health()
        assert h["grok"]["ok"] is True and h["grok"]["bots"] == {"parents": True, "owner": True} and h["claude"] is True
        # _probe parsing, subprocess mocked
        dl._PROBES.clear()
        with mock.patch.object(dl, "_harness", return_value='PROBE {"composer": false, "login": true}\n'):
            assert dl._probe("parents") == (False, "logged out")
        with mock.patch.object(dl, "_harness", return_value='PROBE {"composer": true, "login": false}\n'):
            assert dl._probe("parents") == (True, "ok")
    finally:
        dl._PROBES.clear()
        setmode(None)

def t_health_recent_asks():
    now = time.time()
    failures = {bot: {"t": now - age, "ok": False}
                for bot, age in (("payments", 60), ("parents", 60), ("revive", 3601))}
    with mock.patch.dict(os.environ, {"FORGE_DAYCARE_LLM": "grok", "FORGE_GROK_BOTS": "parents,owner"}), \
            mock.patch.dict(dl._LAST, failures, clear=True), mock.patch.dict(dl._PROBES, clear=True), \
            mock.patch.object(dl, "_key", return_value=None), \
            mock.patch.object(dl, "_probe", return_value=(True, "ok")) as probe:
        h = dl.health()["grok"]
        assert h == {"ok": False, "bots": {"parents": False, "owner": True},
                     "detail": "owner: ok; parents: last ask failed; payments: last ask failed"}, h
        probe.assert_called_once_with("owner")
        dl._LAST["payments"] = {"t": now, "ok": True}
        dl._LAST["parents"]["t"] = now - 3601
        h = dl.health()["grok"]
        assert h == {"ok": True, "bots": {"parents": True, "owner": True}, "detail": "parents: ok; owner: ok"}, h
        assert probe.call_args_list == [mock.call("owner"), mock.call("parents")]


@mock.patch.dict(os.environ, {"FORGE_GROK_CDP_PARENTS": "", "BU_CDP_URL": ""})
def t_leak_guard_and_tap_only():
    sys_, usr = "Call us 215-555-0100.", "parent texted from 267-555-0199 mail a@b.com"
    for reply, bad in (("ok call 215-555-0100 or a@b.com", False), ("ok call 610 555 0142", True),
                       ("write to other@family.com", True), ("tour Dec 3, 2026-12-03", False)):
        out = "<<<GROK_REPLY\n%s\nGROK_REPLY>>>\n" % reply
        with mock.patch.object(dl, "_harness", return_value=out):
            try:
                got = dl._grok_ask(sys_, usr, "parents")
                assert not bad and got == reply, reply
            except RuntimeError as e:
                assert bad and "contact data" in str(e), (reply, e)
    with mock.patch.object(dl, "_harness", return_value="<<<GROK_REPLY\nx\nGROK_REPLY>>>\n") as h:
        dl._grok_ask("S", "U", "parents")
        assert "Do not open links, search the web or run code." in h.call_args.args[0]
    import daycare_replies as dr
    with mock.patch.object(dr, "AUTO", True), mock.patch.object(dr.forge_ops, "paused", return_value=False), \
         mock.patch.object(dr.daycare_leads, "in_hours", return_value=True), mock.patch.object(dr.daycare_llm, "mode", return_value="grok"):
        assert dr.auto_send(object(), 1.0) == {"sent": 0, "skipped": "grok_drafts_are_tap_only"}

def t_grok_only_needs_no_claude():
    def env(m, fb):
        return mock.patch.dict(os.environ, {"FORGE_DAYCARE_LLM": m, "FORGE_DAYCARE_FALLBACK": fb})
    with env("grok", "none"):
        assert dl.claude_needed() is False
        with mock.patch.object(dl, "_grok_ask", return_value="hi"), \
             mock.patch.object(dl, "_ask_claude", side_effect=AssertionError("claude called")):
            assert dl.draft("s", "u", key=None) == "hi", "no Anthropic key needed"
    for m, fb in (("grok", "claude"), ("claude", "none"), ("shadow", "none")):
        with env(m, fb):
            assert dl.claude_needed() is True, (m, fb)

@mock.patch.dict(os.environ, {"FORGE_GROK_CDP_PARENTS": "", "BU_CDP_URL": ""})
def t_not_sent_and_too_long():
    with mock.patch.object(dl, "_harness", return_value="GROK_NOT_SENT\n"):
        try:
            dl._grok_ask("S", "U", "parents")
            raise AssertionError("must raise")
        except RuntimeError as e:
            assert "did not accept" in str(e)
    with mock.patch.object(dl, "_harness", side_effect=AssertionError("never sent")):
        try:
            dl._grok_ask("S" * 61000, "U", "parents")
            raise AssertionError("must raise")
        except RuntimeError as e:
            assert "too long" in str(e)
    with mock.patch.object(dl, "_harness", return_value="<<<GROK_REPLY\nx\nGROK_REPLY>>>\n") as h:
        dl._grok_ask("S" * 5000, "U", "parents")
        assert h.call_args.args[0].count("insertText") == 1 and "range(0, len(prompt), 1500)" in h.call_args.args[0]


def t_brief_timeout():
    seen = []
    def fake(script, bot, timeout):
        seen.append((bot, timeout))
        return "<<<GROK_REPLY\nx\nGROK_REPLY>>>\n"
    env = {k: v for k, v in os.environ.items() if not k.startswith("FORGE_GROK_TIMEOUT")}
    with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(dl, "_harness", fake):
        dl._grok_ask("s", "u", "brief")
        dl._grok_ask("s", "u", "parents")
        os.environ["FORGE_GROK_TIMEOUT"] = "90"
        dl._grok_ask("s", "u", "brief")                       # plain timeout does not touch brief
        dl._grok_ask("s", "u", "parents")
        os.environ["FORGE_GROK_TIMEOUT_BRIEF"] = "300"
        dl._grok_ask("s", "u", "brief")
        dl._grok_ask("s", "u", "parents")
        dl._grok_ask("s", "u", "brief", timeout=15)           # explicit arg still wins
    assert seen == [("brief", 300), ("parents", 180), ("brief", 300), ("parents", 150),
                    ("brief", 360), ("parents", 150), ("brief", 75)], seen   # harness gets timeout + 60


for name, fn in (("mode parsing", t_mode), ("claude mode never touches grok", t_claude_never_touches_grok),
                 ("shadow returns claude, logs grok", t_shadow), ("grok falls back to claude + hook", t_grok_fallback),
                 ("grok-only raises and records outage without calling Claude", t_grok_no_fallback),
                 ("strip_stop", t_strip_stop), ("grok transport (mocked)", t_grok_transport),
                 ("connector wording needs owner, opt-in and permission for this round", t_connectors_prefix),
                 ("CDP target override, shared fallback, and local default", t_cdp_targets),
                 ("CDP outage falls back and is distinct from logout", t_host_unreachable),
                 ("health never raises", t_health),
                 ("recent ask failures affect health without probing the failed bots", t_health_recent_asks),
                 ("leak guard, no-links prefix, grok drafts tap-only", t_leak_guard_and_tap_only),
                 ("grok-only needs no Claude key or credits", t_grok_only_needs_no_claude),
                 ("unsent message and oversize prompt raise", t_not_sent_and_too_long),
                 ("brief bot gets its own longer timeout", t_brief_timeout)):
    run(name, fn)
print("daycare_llm OK")
