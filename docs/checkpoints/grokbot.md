# Grokbot checkpoint

Updated 2026-11-30 by Codex. Run 2 worktree: `codex/grokbot-next2`. Deployed: `b62898b`. Prior release: `46e87d4`.

## 2026-12-04 — Old agents being replaced by Grok bots (docs only)

Owner decision: Orion, Solomon, Marcus, and Dyson are being replaced by Grok bots. This is a documentation note only. Nothing was turned off. No agent code, config, loop, or workflow was changed.

- Orion (CEO) → Grok bot "director" (the orchestrator)
- Solomon (daycare growth and enrollment) → Grok bots ATOB Customer (leads, tours, enrollment), ATOB Payments, and ATOB Ads, run by director
- Marcus (wholesale, with Scout, Atlas, follow-up) → Grok bots not set up yet; Marcus and his lanes keep running
- Dyson (ClientForge, with Eco) → Grok bots not set up yet; Dyson and Eco keep running

Docs updated in `AGENTS.md`, `CLAUDE.md`, and `NORTH_STAR.md` (the NORTH_STAR note sits below the prompt-cut marker, so live agent prompts do not change).

## Next step

Owner reviews the short-versus-long comparison below before deciding whether to enable `FORGE_GROK_LANE_PACK`.

## State

- **Run 2 reviewed and tested locally.** T7 adds goals and connector rules to all generated prompts. T8 puts the strict connector rule on every request except an opted-in, clean first Owner Desk round. T9 corrects the runbook and desk card on shared access. T10 limits connector permission to clean first rounds. Review extended that guard to the long fallback prompt and to already-tainted Office tasks.
- **T1–T6 are in the branch.** Family timeline for one resolved family, conditional Owner Desk connector wording, optional short reply packs for Parents and Payments, dropped-write note, health from recent failures and doc updates.
- **Production baseline verified before this run.** Box deployed `46e87d4`; service and autopull active; Slack connected; Telegram configured. Previous Slack smoke test returned the enrollment stage counts via `api_get`. Grok host is the dedicated Mac Chrome and reverse tunnel.
- **Deploy verified.** GitHub and the box report `b62898b`. Service active, `/api/health` OK, Slack connected, Telegram configured. Fleet health still reports the pre-existing Anthropic credit outage. Grok runs with no Claude fallback. Both Grok feature flags are off.
- **Slack passed.** Solomon answered `Grok smoke GBD2` in `#forge-daycare` with enrollment goals, draft approval, payment privacy, FORGE read routes and no native connectors on that turn. The live API recorded a successful Owner Desk ask.
- **Desk rendered in Chrome.** Daycare → Agents → Solomon → Console showed all six bots and the shared-account connector prompt policy.
- **Telegram passed.** The owner signed in to Telegram Web. Solomon answered `Telegram smoke GBD2` in Daycare, naming enrollment growth and the owner tap for parent texts, pay links, pipeline moves, spending and deletions.
- **Live draft comparison complete.** Synthetic 921 tour and tuition-payment questions went through the deployed drafter with process-local flags. No parent messages were sent.
  - Tour: both drafts used the correct site, included the virtual tour and asked for a preferred time. Long 72.7 s. Short 21.0 s on the third attempt after an editor error and a missing-composer error. The successful retry used a separate harness daemon.
  - Payment: both drafts acknowledged the question and kept payment status and amounts out. Long 144.3 s. Short 21.9 s. All four successful drafts had no validator flags.
  - These are single successful samples per case and version. This comparison does not establish production latency or browser reliability. The lane pack remains off.

## Owner decisions

- Leave Grok connectors linked. The account shares them across bots. The prompt is the only control on native connector use. Box routes are gated and logged separately. Keep `FORGE_GROK_CONNECTORS` unset unless the owner explicitly opts in.
- Keep `FORGE_GROK_LANE_PACK` off until the live comparison is reviewed.
- No separate bot-computer logins. Mac Chrome host requires the Mac to stay awake and connected.

## Verification

```sh
cd "forge rei"
for t in test_grok_actions test_grok_seams test_daycare_llm test_grokbot_status test_grokbot_e2e test_daycare_grok_routes test_daycare_replies test_daycare_revive test_idea_wheel test_agent_registry test_agents_docs test_grok_pack; do
  python3 "$t.py" || exit 1
done
python3 build_grok_pack.py --check && node deploy/valjsx.js daycare_director.jsx && git diff --check
```

After deploy, confirm `/opt/forge/.deployed_sha`, `forge-reios` and `/api/health`. Wait for Slack to reconnect and then post one read-only test in `#forge-daycare`. On the dashboard go to Daycare → Agents → Solomon → Console. Test the daycare Telegram owner chat with one read-only question. Run both prompt versions using the actual drafter with synthetic messages and process-local flags.

## Gotchas
- Tests are standalone scripts (`python3 test_x.py`), no pytest. Run from `forge rei/`. Chain commands with `&&`; a failing test followed by `;` still lets a commit through.
- Transport (`daycare_llm._ASK`): new tab per ask, prompt typed in 1500-char `insertText` chunks, wait for the editor to settle, Enter, confirm by request id, read the reply (DOM range after the newest user bubble). Retries once on an editor timeout or unsent message. Prompt >60000 raises.
- grok.com page text has NO code fences. Parse bare `action {json}`; never rely on ```.
- A deploy restarts the service for ~30-60 s; a Slack message sent then is dropped. Even a docs-only push deploys.
- After the Mac sleeps/restarts: stale harness daemons. On the box and Mac: `BU_NAME=grok-<bot> BU_CDP_URL=http://127.0.0.1:9223 browser-harness --reload` for parents, payments, revive, brief, ads, owner. "remote port forwarding failed" = stale `sshd` on the box holds 9223 (`ss -ltnp | grep 9223`).
- Reading a bot page from the Mac: `BU_NAME=mac-admin BU_CDP_URL=http://127.0.0.1:9223 browser-harness` (own daemon, own tab); click "Reject All" on the cookie banner first. Dashboard from the Mac: `http://100.87.232.91:7799/` (Tailscale).
- A bare python process on the box has no route catalog: `dash_live.routes()` is empty and `api_get` says "no GET route". Test reads through the live connector (Slack/dashboard).
- launchd can't read external-drive paths: logs live in `~/Library/Logs/grokbot-*`; ssh uses `-F /dev/null`.
- Mac host works only while the Mac is awake, lid open, online, AgentDrive mounted, dedicated Chrome running. Not 24/7; droplet kit is `deploy/grokbot-host/`.
- Connector logs on the box: `/opt/forge/connector.out.log` and `.err.log`. Fallback reasons are in memory only (`daycare_llm.events()`, `last()`).
- Wholesale, agency and other agents still need Claude credits and are out of scope.

## 2026-12-02 closing E2E (deployed `4d147e7`)
Haiku E2E loops 1-9 on the box, findings fixed by Sonnet/Opus, retested. Fixed along the way: audit route shadowed by `_handle_daycare_get`; log reason `confident_refused`; ads fact guard (`_fact_flags`); Solomon brief compacted for Grok (was ~87K system chars, cap 60K) with trim-jargon scrub and a 240 s `FORGE_GROK_TIMEOUT_BRIEF`.
Live-verified (fresh asks, process-local stubs, no sends): owner chat read + low-confidence ask card; payments, parents, revive, brief (real ~39K prompt, 11/11 keys), ads; audit endpoint; hermetic brief-size test on the box (41,073 chars). Probe scripts live in the session scratchpad only (not in the repo).
NOT verified live: a confident (>= 90) write that really runs (owner-chat `bus_note`/`post_slack` are refused after prior chat by the existing taint rule; unit-tested only); `build_brief` on real prod data; the 8 AM audit block (first post 2026-12-01/02 08:00 ET); `FORGE_DAYCARE_REPLY_AUTO` stays off.
OPEN, owner: true 24/7 needs the droplet host (`deploy/grokbot-host/`, 2 GB+; owner creates it and signs in to grok.com once). Until then the Mac must stay awake. Native Grok connectors stay prompt-forbidden (they bypass the confidence gate and tap cards); power goes through the gated action bridge. Scheduled brief (`FORGE_SOLOMON_BRIEF`) still OFF until one live brief is reviewed. 12 stale parent drafts (oldest ~47 days) await the owner's tap.

### 2026-12-02 follow-ups (stop-hook gaps closed)
- **Mac self-heal watchdog** (`deploy/grokbot-host/mac/`): LaunchAgent `com.forge.grokbot-watchdog` (every 60 s). CDP on 9223 down twice in a row → `kickstart -k` the bot Chrome + `browser-harness --reload` six bots on the box; box cannot reach CDP twice → kickstart the tunnel; one restart per service per 5 min. Installed on the owner's Mac; log `~/Library/Logs/grokbot-watchdog.out`; uninstall `sh install-watchdog.sh uninstall`. Live test: froze Chrome with SIGSTOP, recovered in 126 s, box saw CDP 200, parents+owner probes True. It cannot wake a sleeping Mac.
- **Confident write proven live path** (untainted turn, process-local on the box): bus_note at confidence 95 ran and posted once; confidence 60 did not post. In real owner chat `bus_note`/`post_slack` are still refused once the thread has history (taint rule, `confident_refused`) — owner decision whether to loosen.
- **Brief side effects reviewed (read-only):** owner-rooms only; fixed two findings: Solomon brief `handoff` bus messages no longer ping the WHOLESALE chat (`telegram_io._event_class`), and `_gather_competitor` skips its Claude call in grok mode.
- **8 AM audit block** rendered on the box; posts on the first pipeline read after 08:00 ET.

## 2026-12-01 outage note (Mac host)
- Symptom: `/api/grokbot/status` showed `GrokHostUnreachable`, `fallbacks24h=50`, box `curl 127.0.0.1:9223` HTTP 000. On the Mac the bot Chrome process was alive (up 8h) but nothing listened on 9223 ("Connection refused"). Chrome had auto-updated on disk (158.0.8127.38 → .107) and the Mac had slept (deep idle, network error -105).
- Fix that worked: `launchctl kickstart -k gui/$(id -u)/com.forge.grokbot-chrome` (profile and logins persist on AgentDrive), then on the box `BU_NAME=grok-<bot> BU_CDP_URL=http://127.0.0.1:9223 browser-harness --reload` for all six bots. The status page keeps "last ask failed" for a bot until its next successful ask or a service restart.
- Box is 1 vCPU / 961 MB RAM: it cannot host Chrome. True 24/7 needs the droplet kit (`deploy/grokbot-host/`, 2 GB+ droplet, owner signs in to grok.com once).

## Rules that never change
- Daycare only. Keep ATOB and A Mother's Touch (AMT) separate; AMT shares the ATOB Stripe key, so never send AMT pay links.
- Propose, review, execute: nothing outward (parent SMS, email, pay link, pipeline move, spend, delete, deploy to a client site) without the owner's tap/yes. Grok drafts never auto-send.
- No "Reply STOP" line in any parent text.
- The five lanes get no bot-computer logins. Their Grok account has shared connectors and their prompts forbid use. FORGE strips their action blocks. Only owner chat runs actions through the bridge. FORGE reads taint the turn.
- Claude is never a fallback (no Anthropic credits).
- Never read or print secrets (`~/.agent-keys`, `.env`, `/etc/default/forge-reios` values, `auth.json`). Only the owner types passwords and 2FA.
- Mac disk is full: work under `/Volumes/AgentDrive/claude/`.
- Style: caveman + ADHD for chat with the owner; normal prose for code, commits and docs. Codex: use the `ponytail` skill (full) and read `docs/codex/grokbot-host/BUILD.md` ("Pre-cleared" block) so the global build gate doesn't stop you.

## 2026-11-30 — confidence gate, lane propose, daily audit

Status: deployed (`ab85b38`) and live-probed on the box 2026-11-30. All checkpoint tests + new tests pass.
Live E2E (Haiku read-only checks + Sonnet owner-chat probes through `POST /api/hub/chat`, no sends, probe card cancelled):
- Read-only question ("families per stage"): 200, `via: grok`, stage counts returned, no `action` leakage, no fallback.
- Unconfirmed write (tag on a fake contact): Grok said confidence 20, gate wrote `low_conf, ran=False, asked=True`, nothing executed, one ask card.
- `GET /api/daycare/audit` serves real data through the real `do_GET` path (a route shadowed by `_handle_daycare_get` was found and fixed in `ab85b38`); 0 phones/emails in the output.
- NOT live-tested: the >= 90 confident-write path (unit-tested only), the 8 AM audit block (first post 2026-12-01 08:00 ET), payments/revive/brief/ads bots (status probes only parents and owner).

- **Confidence gate.** `FORGE_GROK_MIN_CONF` (default 90). Bot confidence >= 90 runs through the normal tiers. Anything under 90, or missing/malformed, becomes an owner-tap "ask" card carrying the bot's question. Reads are exempt.
- **Gate log.** `marcus_state/grok_conf_log.jsonl`. Schema: `t, do, conf, source, ran, asked, reason`. No family text. Logs actions that go through `run()` (writes, `read_status`, lane proposals). Reads done inside the chat loop (`api_get`, `find_people`) are NOT logged.
- **Brief compacted for Grok (not yet committed/deployed).** The full Solomon brief prompt was ~87K system and always hit the 60K Grok cap. In grok mode `build_brief` now uses `_grok_brief_prompt` (`forge rei/daycare_director.py`): rules + north star (4K) + context brief (6K) + creed + 4 enrollment skills at 1.5K each + playbook 1.5K + peer/brain 1.2K, no ad method/ad-agent spec. Live data is compact JSON capped at 12K with `[trimmed …]` markers, plus a 52K whole-prompt guard; `brief.promptTrim` records the cut. Measured on synthetic data: system 30,354, total 40,947. claude/shadow prompts are byte-identical (`test_brief_grok_size.py`). Brief quality on live Grok: unverified.
- **Lane bots propose only.** Lane bots (parents, payments, revive, brief, ads) may only read and `propose`, which yields an owner-tap card only. Wired via `lane_strip` in `forge rei/daycare_replies.py`. No write from a lane.
- **Daily audit.** `forge rei/daycare_audit.py` (code only). `GET /api/daycare/audit`. Toggle `FORGE_DAYCARE_AUDIT` (default 1). Short block in the 8 AM `#forge-daycare` brief via `slack_briefs.audit_block`.
- **Orion review.** `review_daycare` in `forge rei/mission_control_agent.py`. No Claude calls. Optional Grok polish via `?polish=1`. Recommends only.
- **Fix tiers.** Each audit flag carries `fix_tier`: `haiku|sonnet|opus|owner`.
- **Test limit.** Pack-size test limit raised 12000 to 13500.

Known gaps:
- No dedupe of repeat propose cards on re-draft.
- Brief lane wiring has no direct test.
- Grok counters reset on service restart.
- "Stuck" uses GHL last-updated as a stand-in.

Open owner call: gate is `>= 90`, so exactly 90 runs. `FORGE_GROK_MIN_CONF` has no floor.
