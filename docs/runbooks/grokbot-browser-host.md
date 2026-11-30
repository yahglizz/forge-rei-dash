# Grokbot browser host

The daycare Grok bots are grok.com web bots. `forge rei/daycare_llm.py` drives them with `browser-harness`,
which needs a Chrome that is **logged in to grok.com**. Where that Chrome runs decides if it is really 24/7.

## Do not run it on the production box
`root@24.199.81.124` has 1 CPU and 961 MB RAM (about 510 MB free) and runs the live dashboard and loops.
Chrome for six bots would run it out of memory and take the dashboard down. Checked 2026-11-29: no Chrome,
xvfb or browser-harness installed there.

## Options (owner picks one)
| Option | 24/7 | Cost | Notes |
|---|---|---|---|
| A. Small dedicated droplet (2 GB+, separate from prod) running Chrome + xvfb + noVNC | yes | a few dollars a month, owner creates it | Isolated from production. Recommended. [Owner setup kit](../../deploy/grokbot-host/README.md). |
| B. Browser Use cloud browser (`start_remote_daemon`, needs `BROWSER_USE_API_KEY`) | yes | billed until timeout | No machine to run. Cloud profile keeps the login. |
| C. The owner's Mac Chrome over Tailscale (`BU_CDP_URL`) | only while the Mac is awake | free | Fine for the shadow test, not for 24/7. |

## Wiring (any option)
1. On the host, start Chrome with `--remote-debugging-port=9222 --user-data-dir=<path>` (isolated profile).
2. Owner logs in to grok.com once in that Chrome (and later the logins each bot's own computer needs).
3. Copy `forge rei/marcus_state/grok_bots.json` to the box's `marcus_state/`.
4. On the box set `BU_CDP_URL=http://<host>:9222` (over Tailscale, never the public internet), `FORGE_GROK_TIMEOUT=120`.
5. `FORGE_DAYCARE_LLM=shadow`, restart `forge-reios`, watch `GET /api/grokbot/status`, compare `marcus_state/daycare_llm_shadow.jsonl`.
6. Only after the owner OKs the shadow compare: `FORGE_DAYCARE_LLM=grok`.
Kill switch: `FORGE_DAYCARE_LLM=claude` (default).

## Grok-only (owner decision 2026-11-30: no more Anthropic credits)
On the box set `FORGE_DAYCARE_LLM=grok` and `FORGE_DAYCARE_FALLBACK=none` (after shadow looks good). Then no Anthropic key or credit is
needed for Replies, Revive, Brief, Ads or Solomon's chat. When Grok is down nothing is drafted: one alert an hour to the daycare chat
(`Grok down, no Claude backup. Replies are paused.`), and the owner replies by hand. Wholesale, agency and other agents still need Claude.

## Logins by bot (security rule, 2026-11-30)
A Grok bot reads text and has a computer. Parent texts are untrusted: a parent could write instructions meant for the bot.
- **ATOB Parents, Payments, Revive, Brief, Ads** read parent- or family-derived text. Their computers get **no logins**: no Stripe,
  GHL, Supabase, Slack, or email. They draft text only. Every ask also tells them not to open links, search the web or run code.
- **Owner Desk** reads only the owner's own messages. It is the only bot whose computer may be logged in to anything, and only to
  what the owner types in (read-only roles where the service has them).
- Grok's reply is dropped (Claude takes over) if it contains an email or a 10+ digit number we did not send it; Grok drafts are never auto-sent.
- Chat threads are shared per bot (one running chat). The per-ask "forget earlier families" line is a best effort, not a wall.

## Mac host (live 2026-11-30, owner chose "do it on the Mac")
Option C, done with a reverse SSH tunnel instead of Tailscale, so only the box's own localhost can reach the browser:
- Mac: a **dedicated** Chrome profile `/Volumes/AgentDrive/claude/grokbot-chrome` on `127.0.0.1:9223`, only logged in to grok.com. Never tunnel the
  owner's main Chrome (it listens on 9222 and holds every account they are signed in to).
- Mac launch agents (copies in `deploy/grokbot-host/mac/`): `com.forge.grokbot-chrome` (that Chrome), `com.forge.grokbot-tunnel`
  (`ssh -R 127.0.0.1:9223:127.0.0.1:9223` to the box; `-F /dev/null` because launchd cannot read `~/.ssh/config`'s include on the external drive),
  `com.forge.grokbot-awake` (`caffeinate -i`). Logs go to `~/Library/Logs/grokbot-*.err` (launchd cannot write logs to the external drive).
- Box: `browser-harness` in `/opt/forge/harness-venv` (symlink `/usr/local/bin/browser-harness`), box env `BU_CDP_URL=http://127.0.0.1:9223`.
- Limits: works only while the Mac is awake, on the network, lid open, AgentDrive mounted and Chrome running. Not 24/7. Stop everything:
  `launchctl bootout gui/$(id -u)/com.forge.grokbot-{chrome,tunnel,awake}`. For real 24/7 use the droplet kit.
