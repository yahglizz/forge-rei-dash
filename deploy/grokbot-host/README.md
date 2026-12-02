# Grokbot browser host

1. Create a fresh Ubuntu 24.04 droplet with 2 GB RAM; keep SSH access.
2. Copy this folder and the browser-harness source to it.
3. Run `sudo bash setup.sh <browser-harness-source-path>` from this folder. Omit path to skip harness install.
4. Run `sudo tailscale up`, authorize the host, then set the VNC password yourself: `sudo -u grokbot x11vnc -storepasswd /home/grokbot/.vnc/passwd && sudo systemctl start grok-novnc`.
5. Serve ports over Tailscale: `sudo tailscale serve --tcp 9222 tcp://127.0.0.1:9222` and `sudo tailscale serve --tcp 6080 tcp://127.0.0.1:6080`.
6. Lock the firewall (do this while your SSH session stays open): `sudo ufw default deny incoming && sudo ufw allow OpenSSH && sudo ufw allow in on tailscale0 && sudo ufw enable`.
7. Open noVNC at `http://<TAILSCALE_IP>:6080/vnc.html` from a Tailscale-connected device; log in to grok.com once.
8. Copy `forge rei/marcus_state/grok_bots.json` to the dashboard box's `marcus_state/` directory.
9. Set dashboard box `BU_CDP_URL=http://<TAILSCALE_IP>:9222` and `FORGE_GROK_TIMEOUT=120`.
10. Keep `FORGE_DAYCARE_LLM=claude` until owner approves shadow comparison.
11. Tailscale ACL (admin console): tag the droplet `tag:grok-host` and the dashboard box `tag:forge-box`; allow `tag:forge-box` -> `tag:grok-host:9222` and your own devices -> `tag:grok-host:6080`; nothing else. CDP has no password: whoever reaches 9222 controls the logged-in browser.

## Mac host watchdog (stopgap until the droplet host exists)

`mac/grokbot-watchdog.sh` runs every 60 s under launchd (`com.forge.grokbot-watchdog`). Each run:

1. Checks the bot Chrome on `127.0.0.1:9223`. After 2 failed runs in a row it runs `launchctl kickstart -k` on `com.forge.grokbot-chrome`, waits up to 40 s, then runs `browser-harness --reload` on the box for parents, payments, revive, brief, ads and owner.
2. If Chrome answers, it asks the box (over ssh) whether it can reach the tunnel. After 2 failures in a row it kickstarts `com.forge.grokbot-tunnel`.
3. Each service restarts at most once per 5 minutes. It always exits 0 and stops itself after about 3 minutes.

Install (copies the script to `~/Library/Application Support/forge-grokbot/` because launchd cannot read `/Volumes/AgentDrive`): `sh deploy/grokbot-host/mac/install-watchdog.sh`. Uninstall: `sh deploy/grokbot-host/mac/install-watchdog.sh uninstall`.

Log: `tail -f ~/Library/Logs/grokbot-watchdog.out` (one line per failure, restart or reload; nothing is logged while healthy). Errors: `~/Library/Logs/grokbot-watchdog.err`. Test without touching anything: `sh deploy/grokbot-host/mac/test_watchdog.sh`.

Limits: it cannot wake a sleeping Mac, and while the Mac sleeps nothing runs (launchd timers pause too). The Mac must stay awake (`com.forge.grokbot-awake`), online, with AgentDrive mounted. A restarted Chrome keeps its logins (profile on AgentDrive), but if grok.com signs out, only the owner can log in again. True 24/7 still needs the droplet host above.
