# Grokbot (daycare agents on grok.com Bots) checkpoint
Updated: 2026-11-30 ~11:45 ET by Claude | Last commit: 68d2831 + the commit that adds this file | Branch: claude/admiring-wright-ce0c29 (pushes go to origin/main; box autopulls)
App code is in `forge rei/` (space in the name, quote it). Bot instruction files: `forge-daycare/grok/` (built by `forge rei/build_grok_pack.py`, check with `--check`).

## NEXT STEP (do this first)
Owner decisions are the blocker, not code:
1. **Connectors.** In grok.com the owner added Stripe, Vercel, Supabase, Slack, Gmail, Google Calendar, Tailscale, HighLevel, DigitalOcean. They are ACCOUNT-level (sidebar "Connect apps"); the composer "+" menu only has "Upload a file / Files", so there is no per-bot switch and the "Tools enabled" column shows "—" for all. Unknown whether a bot can use them. Recommendation: connectors for Owner Desk only, read-only where offered; the five parent-text bots must have none (a parent text could inject "use Stripe/GHL/Gmail"). Never enable Gmail send, DigitalOcean, Vercel deploy, Stripe writes. Owner clicks the toggles. Once decided, set `FORGE_GROK_CONNECTORS` on the box (names only) so the dashboard card lists them.
2. **Logins** for the bots' own computers: same stance (Owner Desk only, owner types them). No logins for the five parent-text bots.
3. Then live-test what is still untested (list below).

## State
Verified live (ran it, saw it):
- Box env: `FORGE_DAYCARE_LLM=grok`, `FORGE_DAYCARE_FALLBACK=none`, `BU_CDP_URL=http://127.0.0.1:9223`. Mac dedicated Chrome + reverse tunnel + caffeinate (launchd `com.forge.grokbot-*`) reach the box.
- **Slack owner chat works end to end (68d2831):** asked "how many families are on each board", Grok replied `action api_get /api/daycare/pipeline`, the box ran the read, Grok answered with real numbers in 39 s. The read result was cut at 3500 chars then, so only 2 boards showed; fixed after (compact results, cap 9000), not re-run yet.
- Owner turn on the box through `grok_actions.owner_chat`: 3 asks of ~20 s each, prompt 4.6K chars.
Pushed, unit-tested, NOT verified live:
- `_squeeze` + `READ_CAP=9000`; `daycare_llm.last()` per-bot last use; `grokbot_status.status()["bots"]` six-bot roster + `lastAction`; Grokbot desk card on Solomon's page (`daycare_director.jsx`, `DdrGrokDesk`); agent-bus mirror of Owner Desk actions (skipped when the turn is tainted).
Not tested live at all: Telegram owner chat, Revive/Brief/Ads on Grok, Payments bot routing, real parent traffic, voicemail/call logic.

## What changed this stretch (why)
- **grok.com bots have NO instruction field.** Edit Profile is only name/title/description; Library is empty. So every instruction travels in each message from the box (`daycare_llm._grok_ask`). That is why prompt size mattered.
- **Root cause of "grok did not accept the message":** grok.com only renders the last ~4 user bubbles, so the old check "user-message count rose" never fired once the chat was long. Grok had the message and answered. Fix: a `REQUEST ID req-xxxx` is prefixed to every prompt and we look for it in the newest user bubble (41642e3). Earlier fixes (chunking 1500, wait for editor, retry once) stay.
- **Simple instructions:** `ATOB-BOT.md` (core, 45 lines: 10 plain rules, reporting, actions, facts) + one short lane file per bot (`-owner`, `-parents`, `-payments`, `-revive`, `-brief`, `-ads`). Owner Desk now runs on core + owner lane (~4.6K chars) instead of the 18-30K director prompt. `FORGE_GROK_OWNER_FULL=1` (or a missing pack) falls back to the long director prompt. Parents/Payments/Revive/Brief/Ads still send their old long rubrics from code; the short lane files are NOT wired for them yet (voice quality: owner should review before switching).
- `grok_actions.parse` accepts bare `action {json}` anywhere in a line (grok page text has no fences).

## Open questions for the owner
- Which connectors on which bot (see NEXT STEP). The dedicated Chrome (port 9223, tunneled to the box) now has Gmail, Slack, Vercel, DigitalOcean, GHL, Supabase tabs signed in. The tunnel gives the box full control of that Chrome. Recommend signing those out / closing them after connector setup, and never signing parent-text bots into anything.
- Switch Parents/Payments to the short lane files? (needs a side-by-side draft check first.)
- Taint policy: any thread history or any read makes a turn tainted, so `post_slack`/`bus_note` are refused after reads. Needs an owner call on a "clean row" rule.

## How to verify (exact commands)
```
cd "forge rei"
for t in test_grok_actions test_grok_seams test_daycare_llm test_grokbot_status test_grokbot_e2e test_daycare_grok_routes test_daycare_replies test_daycare_revive test_idea_wheel test_agent_registry test_agents_docs; do printf "$t: "; python3 $t.py 2>&1 | tail -1; done
python3 build_grok_pack.py --check; node deploy/valjsx.js daycare_director.jsx
# deploy: git push origin HEAD:main, then wait for the box:  ssh -i ~/.ssh/forge_droplet -o IdentitiesOnly=yes root@24.199.81.124 'cat /opt/forge/.deployed_sha'
# Slack live test: post a read-only question in #forge-daycare (id C0CGX39K3QW) AFTER the deploy restart finishes (a message sent during the restart is lost), read the channel ~60 s later.
# Owner turn on the box (prints each ask: sizes, seconds, first 220 chars): see git history of this file or run grok_actions.owner_chat with a spy on daycare_llm._grok_ask.
```
Six older tests fail on a clean checkout and are not ours: test_agent_gateway, test_ai_health, test_chat_gateway, test_claude_retry, test_mac_link, test_slack_rooms.

## Gotchas
- Tests are standalone scripts (`python3 test_x.py`), no pytest. Run from `forge rei/`.
- Transport (`daycare_llm._ASK`): new tab per ask, prompt typed in 1500-char `insertText` chunks, wait for the editor to settle, Enter, confirm by request id, then read the reply (DOM range after the newest user bubble). Retries once on an editor timeout or unsent message. Prompt >60000 raises.
- grok.com page text has NO code fences. Parse bare `action {json}`; never rely on ```.
- A deploy restarts the service for ~30 s; a Slack message sent then is dropped. Even a docs-only push deploys.
- After the Mac sleeps/restarts: stale harness daemons. On the box and Mac: `BU_NAME=grok-<bot> BU_CDP_URL=http://127.0.0.1:9223 browser-harness --reload` for parents, payments, revive, brief, ads, owner. "remote port forwarding failed" = stale `sshd` on the box holds 9223 (`ss -ltnp | grep 9223`).
- Reading a bot page from the Mac: `BU_NAME=mac-admin BU_CDP_URL=http://127.0.0.1:9223 browser-harness` (own daemon, own tab). Click "Reject All" on the cookie banner first.
- The standalone box python process has no route catalog: `dash_live.routes()` is empty there and `api_get` says "no GET route". Test reads through the live connector (Slack/dashboard), not a bare script.
- launchd can't read external-drive paths: logs live in `~/Library/Logs/grokbot-*`; ssh uses `-F /dev/null`.
- Mac host works only while the Mac is awake, lid open, online, AgentDrive mounted, dedicated Chrome running. Not 24/7; droplet kit is `deploy/grokbot-host/`.
- Connector logs on the box: `/opt/forge/connector.out.log` and `.err.log`. Fallback reasons are in memory only (`daycare_llm.events()`, `last()`).
- Wholesale, agency and other agents still need Claude credits and are out of scope.

## Rules that never change
- Daycare only. Keep ATOB and A Mother's Touch (AMT) separate; AMT shares the ATOB Stripe key, so never send AMT pay links.
- Propose, review, execute: nothing outward (parent SMS, email, pay link, pipeline move, spend, delete, deploy to a client site) without the owner's tap/yes. Grok drafts never auto-send.
- No "Reply STOP" line in any parent text.
- Parent-facing bots (Parents, Payments, Revive, Brief, Ads) get no logins and no connectors; their action blocks are stripped, never run. Only `source == "owner_chat"` runs actions; every read taints the turn so later writes are taps.
- Claude is never a fallback (no Anthropic credits).
- Never read or print secrets (`~/.agent-keys`, `.env`, `/etc/default/forge-reios` values, `auth.json`). Only the owner types passwords and 2FA.
- Mac disk is full: work under `/Volumes/AgentDrive/claude/`.
- Style: caveman + ADHD for chat with the owner; normal prose for code, commits and docs. Codex: use the `ponytail` skill and read `docs/codex/grokbot-host/BUILD.md` ("Pre-cleared" block).
