Read docs/codex/grokbot-host/BUILD.md first (Pre-cleared block applies) and follow it. You are lane 5 (main). Ponytail, full.

Owner decision 2026-11-30: NO more Anthropic credits. The daycare runs on Grok only. Claude can never answer, so "Claude took over" is
false and calling Claude just throws "credit balance exhausted". Add a no-Claude policy.

Build:
1. `daycare_llm.py`: new env `FORGE_DAYCARE_FALLBACK` = `claude` (default, today's behaviour) | `none`. Helper `fallback_on()` -> bool.
   In `_route` (mode grok): when Grok fails and fallback is `none`, record the event (`_fallback("NoFallback: ...", bot)`), then raise a new
   `GrokUnavailable(RuntimeError)` with a short message ("grok down, no fallback: <reason>"). Do NOT call `ask_claude`. Mode `claude` and
   `shadow` are unchanged. `health()["claude"]` stays but add `health()["fallback"] = "claude"|"none"`.
2. `grok_actions.owner_chat`: on Grok failure with fallback `none`, do not call `old_path()` (that is Claude). Return
   `{"reply": "Not done: Grok bot is down. Fix: check the Grok host and log in to grok.com.", "agent": "Solomon", "via": "grok"}`.
   Shadow mode still runs `old_path()`. Every other seam that calls `owner_chat` gets this for free — verify by reading
   `agents_hub.py` (~L456), `slack_inbound.py` (~L495), `telegram_io.py` (~L1343); edit them only if they call Claude themselves around it.
3. `grokbot_status.py`: the alert text from `_on_fallback` is "Grok bot down, Claude took over..." — when `daycare_llm.fallback_on()` is False
   (policy none) say instead: `Grok down, no Claude backup. Replies are paused. Needs you: log Grok back in or check the Grok host.`
   (host-unreachable variant: `Grok host down. Replies are paused. Check the Grok browser host.`). Still at most once an hour.
   In `status()`, when policy is none, the `claude` value must be `None` (not used), not false, so nothing reads it as broken.
4. `grokbot_e2e.py`: the Claude check prints `WARN Claude: not used (fallback none)` when the status `claude` is None or `fallback` is `none`.
5. Tests in the existing test files: policy none raises `GrokUnavailable` and never calls `_ask_claude`; default policy still falls back;
   owner_chat returns the "Not done" reply and never calls old_path; status/alert wording; e2e WARN. Fake everything.
Done when `test_daycare_llm.py`, `test_grok_actions.py`, `test_grokbot_status.py`, `test_grokbot_e2e.py`, `test_grok_seams.py`, `test_model_policy.py` pass from `forge rei/`.
