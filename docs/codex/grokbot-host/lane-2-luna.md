Read docs/codex/grokbot-host/BUILD.md first and follow it. You are lane 2 (easy, files only). Use the ponytail skill, full.

Goal: a provisioning kit the OWNER runs by hand on a fresh Ubuntu 24.04 droplet (2 GB RAM). You only write files. You never run them.

Create in `deploy/grokbot-host/`:
- `setup.sh` — idempotent, `set -euo pipefail`, run as root once. Installs: google-chrome-stable (official apt repo), xvfb,
  x11vnc, novnc + websockify, python3-pip, tailscale (official script line; owner runs `tailscale up` themselves, script prints
  that step), browser-harness (`pip install` from the path the owner passes as `$1`; do NOT guess a URL — if `$1` is empty, print
  the step and skip). Creates a non-root user `grokbot`. Does not set any password.
- `systemd/grok-xvfb.service`, `systemd/grok-chrome.service` (Chrome headed on the xvfb display, `--remote-debugging-port=9222`
  bound to 127.0.0.1 only, `--user-data-dir=/home/grokbot/chrome-profile`, Restart=always),
  `systemd/grok-novnc.service` (x11vnc + websockify, listening on 127.0.0.1 only).
- Remote access rule: nothing listens on a public interface. The dashboard box reaches CDP through Tailscale only; document
  `tailscale serve --tcp 9222 tcp://127.0.0.1:9222` (and the same for noVNC 6080) as the way, and say ufw denies everything
  inbound except tailscale0 and ssh.
- `README.md` — numbered owner steps (create droplet, run setup, `tailscale up`, open noVNC through Tailscale, log in to
  grok.com once, copy `grok_bots.json`, set `BU_CDP_URL` on the dashboard box). At most 25 lines.
- Edit `docs/runbooks/grokbot-browser-host.md`: Option A row links to `deploy/grokbot-host/README.md`. Nothing else.

Checks you can run: `bash -n deploy/grokbot-host/setup.sh`; `python3 - <<'P'` that every `.service` file has `[Unit]`,
`[Service]`, `[Install]` sections. shellcheck is not installed; say so, don't claim it passed.
Unknown package names or repo URLs: write `# TODO verify` and list them in your report. Do not invent.
