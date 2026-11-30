#!/usr/bin/env bash
set -euo pipefail

if [[ ${EUID} -ne 0 ]]; then
  echo "Run as root: bash setup.sh [browser-harness-source-path]" >&2
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates curl gnupg xvfb x11vnc novnc python3-pip python3-venv python3-websockify

install -d -m 0755 /etc/apt/keyrings
curl -fsSL https://dl.google.com/linux/linux_signing_key.pub \
  | gpg --dearmor --yes -o /etc/apt/keyrings/google-chrome.gpg
chmod 0644 /etc/apt/keyrings/google-chrome.gpg
echo 'deb [arch=amd64 signed-by=/etc/apt/keyrings/google-chrome.gpg] https://dl.google.com/linux/chrome/deb/ stable main' \
  > /etc/apt/sources.list.d/google-chrome.list
apt-get update
apt-get install -y google-chrome-stable

if ! id grokbot >/dev/null 2>&1; then
  useradd --create-home --shell /bin/bash grokbot
fi
install -d -o grokbot -g grokbot -m 0750 /home/grokbot/chrome-profile
install -d -o grokbot -g grokbot -m 0700 /home/grokbot/.vnc

if [[ -n ${1:-} ]]; then
  runuser -u grokbot -- python3 -m venv /home/grokbot/.venv
  runuser -u grokbot -- /home/grokbot/.venv/bin/pip install "$1"
else
  echo 'Browser harness not installed. Later: runuser -u grokbot -- /home/grokbot/.venv/bin/pip install <browser-harness-source-path>'
fi

install -m 0644 systemd/grok-xvfb.service /etc/systemd/system/grok-xvfb.service
install -m 0644 systemd/grok-chrome.service /etc/systemd/system/grok-chrome.service
install -m 0644 systemd/grok-novnc.service /etc/systemd/system/grok-novnc.service
systemctl daemon-reload
systemctl enable grok-novnc.service   # starts after you set the VNC password (README step 4)
systemctl enable --now grok-xvfb.service grok-chrome.service

if ! command -v tailscale >/dev/null 2>&1; then
  curl -fsSL https://tailscale.com/install.sh | sh   # official installer
fi

echo 'Next: run tailscale up and authorize this host.'
echo 'After Tailscale is connected, expose CDP only over Tailscale: tailscale serve --tcp 9222 tcp://127.0.0.1:9222'
echo 'Expose noVNC only over Tailscale: tailscale serve --tcp 6080 tcp://127.0.0.1:6080'
echo 'Set ufw to deny inbound by default; allow ssh and traffic arriving on tailscale0 only.'
echo 'VNC password: you type it. Run: sudo -u grokbot x11vnc -storepasswd /home/grokbot/.vnc/passwd && sudo systemctl start grok-novnc'
echo 'Tailscale ACL: allow tcp:9222 ONLY from the dashboard box tag, and tcp:6080 ONLY from your own devices. Never open either to the whole tailnet.'
