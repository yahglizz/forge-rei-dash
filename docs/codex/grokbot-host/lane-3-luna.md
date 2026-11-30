Read docs/codex/grokbot-host/BUILD.md first and follow it. You are lane 3 (easy). Use the ponytail skill, full.

Goal: one script the owner runs to do step D (end-to-end test in shadow mode) and get ok/FAIL lines.

Create `forge rei/grokbot_e2e.py` (stdlib only, `python3 grokbot_e2e.py [--base http://127.0.0.1:PORT]`, default from env
`FORGE_BASE` else `http://127.0.0.1:7799` (connector.py `FORGE_PORT` default)). Each check prints
`ok <name>` or `FAIL <name>: <why>`, exit code 1 if any FAIL. Read-only: GET requests and imports only. It sends NO message,
makes NO write, and never prints a key or a family name/phone.
Checks:
1. `GET /api/grokbot/status` returns JSON; Grok, Stripe (ATOB and AMT), GHL, Slack, Claude lines present; print each ok/not ok.
2. `daycare_llm.mode()` value printed; warn (not FAIL) if `claude`.
3. `marcus_state/daycare_llm_shadow.jsonl` exists, count rows, print how many in the last 24 h and the latest Grok-vs-Claude
   lengths only (no text).
4. `marcus_state/grok_bots.json` has the six keys: parents, payments, revive, brief, ads, owner.
5. Kill-test instructions printed as text only (log Grok out, expect a Claude draft and one Slack alert). Do not do it.
Add `forge rei/test_grokbot_e2e.py`: fake the HTTP call and the files, assert the ok/FAIL output and the exit code.
Done when `python3 test_grokbot_e2e.py` passes from `forge rei/`.
