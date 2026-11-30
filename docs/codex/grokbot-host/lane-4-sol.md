Read docs/codex/grokbot-host/BUILD.md first (Pre-cleared block applies) and follow it. You are lane 4 (main build). Ponytail, full.

Problem: production has FORGE_CHAT_GATEWAY=1, so the owner's Solomon chat (dashboard, Slack, Telegram) runs on `agent_gateway.chat_local`
(Claude, tool loop) and never reaches the Grok seam `grok_actions.owner_chat` (wired in `agents_hub.py` ~L456 and `slack_inbound.py`
~L495). When `FORGE_DAYCARE_LLM` is `shadow` or `grok`, Solomon chat must go through that seam. `claude` (default) must behave exactly as today.

Build:
1. `agent_gateway.chat_local`: at the top, after the `chat_on()` check, return None when
   `agents_hub.main_agent(agent) == "solomon"` and `daycare_llm.mode() != "claude"`. None already means "caller runs its old path",
   which for the dashboard and Slack is the Grok seam. Import lazily; the function must still never raise.
2. Telegram: `telegram_io.py` ~L1343 falls to `telegram_agent.chat(...)` when chat_local returns None. For agent_id solomon with mode != claude,
   route that fallback through `grok_actions.owner_chat(system_fn, text, old_path, history_text, ...)` with `old_path` = the existing
   `telegram_agent.chat(...)` call and `system_fn` = `agents_hub._director_system("solomon")` (read how agents_hub.py ~L456 builds it
   and copy that call shape exactly). Owner-only is already enforced by `agent_gateway.is_owner(from_id)` — do not widen it; a non-owner
   teammate must NOT reach the Grok action path. Keep the reply dict shape telegram_io expects (`reply`, `cards`, `error`).
3. `grok_actions.py` only if needed to make 2 work. Do not weaken: owner-only actions, 3-action cap, allowlist, taint rule.
4. New `forge rei/test_grok_seams.py` (standalone, prints `ok ...`): (a) mode=claude: chat_local path unchanged for solomon (does not return
   early); (b) mode=shadow/grok: chat_local returns None for solomon and for lane ids that resolve to solomon (e.g. `daycare_replies`), but NOT
   for marcus; (c) Telegram owner turn with mode=grok calls owner_chat once with old_path = telegram_agent.chat, and with Grok failing the
   old path answers; (d) non-owner Telegram turn never calls owner_chat. Fake everything; no network, no subprocess.
Done when `python3 test_grok_seams.py`, `test_grok_actions.py`, `test_daycare_llm.py`, `test_model_policy.py`, `test_agents_docs.py` pass from `forge rei/`.
`test_chat_gateway.py` already fails on a clean checkout: run it before and after and report that its failure output is unchanged, nothing more.
