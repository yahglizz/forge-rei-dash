# Grokbot browser-host build — Codex brief (shared rules)

Owner picked **option A**: a dedicated small droplet runs Chrome (logged in to grok.com) for the daycare Grok bots.
Read first: `docs/runbooks/grokbot-browser-host.md`, `AGENTS.md` (Grokbot paragraph), `forge rei/daycare_llm.py`.
Repo = FORGE dashboard. Python stdlib only. Tests are standalone scripts: `cd "forge rei" && python3 test_x.py` prints `ok ...` lines. No pytest.

## Pre-cleared (read before any global rule in ~/.codex/AGENTS.md)
- The owner approved this build and the build gate is passed. Do NOT ask for "go", do NOT print "Sir, we are ready to build", do NOT wait.
- Storage check is done: AgentDrive is mounted and this worktree is on it. Do NOT run an AgentDrive mount check and do NOT stop on one.
  If a write really fails, paste the exact error line and stop.
- Skip daily-note scripts, brain/memory lookups and graphify. Work from the files named here.

## Rules (same workflow as the Claude agents)
1. **Ponytail, full.** Shortest working diff. Reuse what exists. No new dependency, no abstraction for one caller.
   One runnable check per non-trivial logic (add to the lane's test file). Mark known ceilings with a `ponytail:` comment.
2. **Propose, review, execute.** You write files and run local tests only. You do NOT: commit, push, merge, ssh, create or
   touch any droplet or cloud resource, open a browser, call grok.com, Stripe, GHL, Slack, or any live API, or run `sudo`.
3. **Secrets.** Never read `~/.agent-keys`, `.env*`, `auth.json`. Never print or write a key, token, password or real IP.
   Placeholders only: `<HOST>`, `<TAILSCALE_IP>`.
4. **Only your lane's files** (listed in your lane prompt). Another lane edits the others at the same time. Touch a file outside
   the list = stop and say so in your report.
5. **Never weaken a gate:** draft-only, owner-tap send, parent text never runs an action, no amounts to parents, no "Reply STOP".
   Default `FORGE_DAYCARE_LLM=claude` stays inert.
6. **Report style (employee):** final message at most 6 lines: `Done:` files + test result, `Not done:`, `Needs you:`.
   Unknown = say Unknown. Failed test = paste the failing line. No recap, no sign-off.
7. Existing tests that already fail on a clean checkout (`test_agent_gateway`, `test_ai_health`, `test_chat_gateway`,
   `test_claude_retry`, `test_mac_link`, `test_slack_rooms`) are not yours. Don't fix them.

## Lanes
| Lane | Model | Files |
|---|---|---|
| 1 transport + status | gpt-6.2-sol (main) | `forge rei/daycare_llm.py`, `forge rei/grokbot_status.py`, `forge rei/test_daycare_llm.py`, `forge rei/test_grokbot_status.py` |
| 2 droplet kit | gpt-6-luna | `deploy/grokbot-host/*` (new), `docs/runbooks/grokbot-browser-host.md` |
| 3 E2E check script | gpt-6-luna | `forge rei/grokbot_e2e.py` (new), `forge rei/test_grokbot_e2e.py` (new) |
| 5 grok-only policy | gpt-6.2-sol | `forge rei/daycare_llm.py`, `forge rei/grok_actions.py`, `forge rei/grokbot_status.py`, `forge rei/grokbot_e2e.py`, and their tests (`test_daycare_llm.py`, `test_grok_actions.py`, `test_grokbot_status.py`, `test_grokbot_e2e.py`) |
| 6 route Revive/Brief/Ads | gpt-6-luna | `forge rei/daycare_revive.py`, `forge rei/daycare_director.py`, `forge rei/daycare_ads_autopilot.py`, `forge rei/daycare_ads_studio.py`, `forge rei/test_daycare_revive.py`, `forge rei/test_daycare_grok_routes.py` (new) |
| 4 chat seams | gpt-6.2-sol | `forge rei/agent_gateway.py`, `forge rei/telegram_io.py`, `forge rei/grok_actions.py`, `forge rei/test_grok_seams.py` (new) |

Prompts: `lane-1-sol.md`, `lane-2-luna.md`, `lane-3-luna.md`, `lane-4-sol.md` in this folder. The Claude lead reviews every diff and commits.
