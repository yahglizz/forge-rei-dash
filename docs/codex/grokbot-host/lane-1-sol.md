Read docs/codex/grokbot-host/BUILD.md first and follow it. You are lane 1 (main build). Use the ponytail skill, full.

Goal: make `forge rei/daycare_llm.py` work against a REMOTE Chrome on the dedicated droplet, reached over Tailscale, and make the
status say which part is broken.

Build:
1. Per-bot CDP target. `_harness()` sets `BU_NAME=grok-<bot>`. Add env `FORGE_GROK_CDP_<BOT>` (falls back to `BU_CDP_URL`);
   when set, pass it to browser-harness as `BU_CDP_URL` for that bot only. Keep behaviour unchanged when neither is set.
2. Host reachability, separate from login. Before `_probe`/`_grok_ask` talk to the page, a cheap check that the CDP URL answers
   (`GET <url>/json/version`, stdlib `urllib`, 3 s timeout). Host down must raise a distinct error ("grok host unreachable")
   so health detail and the Slack fallback alert say "host down", not "logged out".
3. `health()` per-bot detail uses three states: `ok`, `logged out`, `host unreachable`. Keep the existing shape of the dict
   (`grok.ok`, `grok.bots`, `grok.detail`); only enrich the detail text.
4. `grokbot_status.py`: its Grok line must show the new detail. Do not change other checks.
5. Tests: extend `test_daycare_llm.py` (env wiring reaches `_harness` env; unreachable host falls back to Claude and records a
   `fallback` event; mode=claude never probes) and `test_grokbot_status.py`. Fake the network with monkeypatching, no real sockets.

Done when: `python3 test_daycare_llm.py`, `python3 test_grokbot_status.py`, `python3 test_grok_actions.py`,
`python3 test_grok_context.py` and `python3 test_model_policy.py` all pass from `forge rei/`.
