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
