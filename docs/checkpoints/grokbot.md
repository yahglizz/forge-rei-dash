# Grokbot (daycare agents on grok.com Bots) checkpoint
Updated: 2026-11-30 ~10:35 ET by Claude | Last commit: 75e7f9c | Branch: claude/grokbot-daycare-agents-d9522c (pushed to origin/main; box autopulls)
Worktree: `/Volumes/AgentDrive/claude/forge-rei-dash/.claude/worktrees/grokbot-daycare-agents-d9522c`. App code is in `forge rei/` (space in the name, quote it).

## NEXT STEP (do this first)
**Owner chat is broken live since 75e7f9c/ed1fff2: Slack reply is "Not done: Grok bot is down".** Cause is NOT the host (pong works, 17s).
The real owner-chat prompt (system ~25-31K chars) is refused by grok.com: transport prints `GROK_NOT_SENT`
("grok did not accept the message"). It worked at b21259a (before the new action note in `grok_actions._action_note()`).
Lowering `FORGE_GROK_SYSTEM_CAP` to 24000 did NOT fix it, so length is not the cause.
**Leading hypothesis (not verified):** the action note contains triple backticks (```action {json}```); typing them via
`execCommand('insertText')` into grok's ProseMirror box triggers a code-block input rule, so Enter adds a newline instead of sending.
Test in flight when Claude stopped: same call with backticks stripped (`ga._action_note=lambda: _o().replace(chr(96),"")`). Result unknown, rerun it.
Fix if confirmed: write the note without backticks (say "an action block: action {json}"), keep parse() tolerant of both forms
(it already handles bare `action {json}`; grok.com page text drops fences). Also check `daycare_llm._ASK` should not send any ``` in any prompt.
Then run the verify block below, commit, push, wait for deploy, re-test in Slack.

## State
Verified live (ran it, saw it), box on commit b21259a era:
- Box env: `FORGE_DAYCARE_LLM=grok`, `FORGE_DAYCARE_FALLBACK=none` (no Claude ever, no Anthropic credits), `BU_CDP_URL=http://127.0.0.1:9223`.
- Mac dedicated Chrome (port 9223, profile `/Volumes/AgentDrive/claude/grokbot-chrome`) + reverse ssh tunnel to the box + caffeinate: launchd agents `com.forge.grokbot-{chrome,tunnel,awake}`. Box reaches Chrome (checked 10:00 ET).
- Parents bot "pong" 13s; synthetic parent draft 27s in voice; dashboard chat to Solomon via Grok; `/api/grokbot/status` ok; `python3 grokbot_e2e.py` ok.
- Slack owner chat reached Grok and answered (~36s) at 8ffc791 era. Bug found: reply showed the action as plain text because grok.com page text drops code fences. Fixed in 8ffc791 (parse bare `action {json}`) — fix NOT yet seen working live because of the NEXT STEP break.
Pushed, unit-tested, NOT verified live:
- ed1fff2/75e7f9c: Owner Desk live reads `api_get` / `find_people` / `route_help` via `dash_live.run_tool`, bounded result loop (MAX_ROUNDS=3, `READ_CAP`=3500), every read taints the turn so later self-run writes are refused (security review item, fixed).
- Payments bot: `daycare_replies._bot_for()` routes threads whose last parent text is about money to bot `payments`.
- Revive now strips action blocks and STOP lines.
Not tested live at all: Telegram owner chat, Revive/Brief/Ads on Grok, Payments bot, real parent traffic, voicemail/call logic.
Haiku audit (read-only, 2026-11-30) verdict: only Owner Desk can act. Remaining gaps, best first:
1. Owner Desk had no result loop and no business reads (now coded, see above, unverified live).
2. `grok_context.context_block` FAMILY TIMELINE never gets a `contact_id` (no caller passes it): `agents_hub.py`, `telegram_io.py`, `slack_inbound.py` call `owner_chat` without it.
3. Taint: any history makes the turn tainted, so `post_slack`/`bus_note` are refused in threads. Needs an owner call on a "clean row" policy.
4. Health probe only checks `parents,owner` (`FORGE_GROK_BOTS`); revive/brief/ads/payments outages are invisible in `grokbot_status.py`. (Each probe costs a Grok message, so adding bots is a tradeoff.)
5. Docs overclaim: runbook says Owner Desk is "logged in"; ATOB-BOT.md promises FAMILY TIMELINE for owner chat.

## Open question for the owner (do not decide for them)
Owner asked for ALL six bots' computers to be logged into Slack, n8n, dashboard, GHL ("full access"). Standing design says only Owner Desk may be
logged in, because the other five read parent text (prompt injection), and a logged-in GHL/Slack browser lets Grok text or post WITHOUT the owner tap.
Claude's recommendation: no logins for the five; Owner Desk gets safe reads through the box (done) and, if the owner insists, logins typed BY THE OWNER
into Owner Desk's computer only. Claude/Codex never type passwords or 2FA. Needs the owner's answer before any login work.

## How to verify (exact commands)
```
cd "forge rei"
for t in test_grok_actions test_grok_seams test_daycare_llm test_grokbot_status test_grokbot_e2e test_daycare_grok_routes test_daycare_replies test_daycare_revive; do printf "$t: "; python3 $t.py 2>&1 | tail -1; done
# deploy: git push origin HEAD:main, then wait for the box:  ssh -i ~/.ssh/forge_droplet -o IdentitiesOnly=yes root@24.199.81.124 'cat /opt/forge/.deployed_sha'
# live owner-chat repro on the box (prints LEN and the fallback reason):
ssh -i ~/.ssh/forge_droplet -o IdentitiesOnly=yes root@24.199.81.124 'cd /opt/forge/forge-rei; set -a; . /etc/default/forge-reios; set +a; python3 -c "import daycare_llm as d, grok_actions as ga, agents_hub; d._fallback=lambda r,b: print(\"FALLBACK\", r[:300]); print(ga.owner_chat(lambda: agents_hub._director_system(\"solomon\"), \"how many families are on each board?\", lambda: {\"reply\":\"OLD\"}, \"\")[\"reply\"][:500])"'
# Slack live test: post a harmless read-only question in #forge-daycare (id C0CGX39K3QW), read the channel after ~60s.
```
Six older tests fail on a clean checkout and are not ours: test_agent_gateway, test_ai_health, test_chat_gateway, test_claude_retry, test_mac_link, test_slack_rooms.

## Gotchas
- Tests are standalone scripts (`python3 test_x.py`), no pytest. Run from `forge rei/`.
- Grok transport: prompt goes in 2500-char chunks via `execCommand('insertText')`, then Enter, then waits for the user-message count to rise. Prompt >60000 raises; owner system trimmed to `FORGE_GROK_SYSTEM_CAP` (30000).
- grok.com page text has NO code fences. Never rely on ``` in replies; parse bare `action {json}`.
- After the Mac sleeps/restarts: tunnel/Chrome restart leaves stale harness daemons. On the box and Mac: `BU_NAME=grok-<bot> BU_CDP_URL=http://127.0.0.1:9223 browser-harness --reload` for each of parents, payments, revive, brief, ads, owner.
- "remote port forwarding failed" on the tunnel = a stale `sshd` on the box holds 9223: `ss -ltnp | grep 9223`, kill that sshd pid only.
- launchd can't read external-drive paths: logs live in `~/Library/Logs/grokbot-*`; ssh uses `-F /dev/null`.
- The Mac host works only while the Mac is awake, lid open, online, AgentDrive mounted, dedicated Chrome running. Not 24/7; the droplet kit is `deploy/grokbot-host/` (owner runs setup.sh).
- Pushing to origin/main deploys to the box within ~2.5 min (autopull, 90s debounce, health gate). Even a docs-only push restarts the service. Commit and push in separate commands (a push once hung inside a compound command).
- Connector logs on the box: `/opt/forge/connector.out.log` and `.err.log`. Grok fallback reasons are in memory only (`daycare_llm.events()`), not on disk; use the repro command above.
- Alerts: when Grok is down with no fallback, one line an hour goes to #forge-daycare ("Grok down, no Claude backup").
- Wholesale, agency and other agents still need Claude credits and are out of scope.

## Rules that never change
- Daycare only. Keep ATOB and A Mother's Touch (AMT) separate; AMT shares the ATOB Stripe key, so never send AMT pay links.
- Propose, review, execute: nothing outward (parent SMS, email, pay link, pipeline move, spend, delete, deploy to a client site) without the owner's tap/yes. Grok drafts never auto-send.
- No "Reply STOP" line in any parent text.
- Parent-facing bots (Parents, Payments, Revive, Brief, Ads) get no logins and their action blocks are stripped, never run. Only `source == "owner_chat"` runs actions.
- Claude is never a fallback (owner decision: no more Anthropic credits).
- Never read or print secrets (`~/.agent-keys`, `.env`, `/etc/default/forge-reios` values, `auth.json`). Only the owner types passwords and 2FA.
- Mac disk is full: work under `/Volumes/AgentDrive/claude/`.
- Style: caveman + ADHD for chat with the owner; normal prose for code, commits and docs. Codex: use the `ponytail` skill and read `docs/codex/grokbot-host/BUILD.md` ("Pre-cleared" block) so the global build gate doesn't stop you.
