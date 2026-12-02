#!/bin/sh
# Grokbot host watchdog. One check per run; launchd calls it every 60 s.
# Restarts the bot Chrome when CDP (127.0.0.1:9223) stops answering, and the
# reverse tunnel when the box cannot reach it. Always exits 0. No secrets logged.
#
# Test overrides: GROKBOT_CDP_URL, GROKBOT_BOX, GROKBOT_STATE_DIR,
# GROKBOT_DRY_RUN=1 (print launchctl/ssh instead of running),
# GROKBOT_BOX_CODE (fake the box's HTTP code, skips ssh).

CDP="${GROKBOT_CDP_URL:-http://127.0.0.1:9223}"
BOX="${GROKBOT_BOX:-root@24.199.81.124}"
S="${GROKBOT_STATE_DIR:-$HOME/Library/Application Support/forge-grokbot}"
DRY="${GROKBOT_DRY_RUN:-}"
KEY="$HOME/.ssh/forge_droplet"
SSH="ssh -F /dev/null -i $KEY -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=8 -o ServerAliveInterval=5 -o ServerAliveCountMax=3"
BOTS="parents payments revive brief ads owner"
MIN_GAP=300   # seconds between restarts of the same service
mkdir -p "$S" 2>/dev/null

# hard guard: never run longer than ~3 min
trap 'exit 0' TERM
( sleep 170; kill -TERM $$ 2>/dev/null ) >/dev/null 2>&1 &
TP=$!
trap 'pkill -P "$TP" 2>/dev/null; kill "$TP" 2>/dev/null' EXIT

log() { echo "$(date '+%Y-%m-%dT%H:%M:%S') $*"; }
get() { v=$(cat "$S/$1" 2>/dev/null); case "$v" in ''|*[!0-9]*) v=0;; esac; echo "$v"; }
put() { echo "$2" > "$S/$1"; }
run() { if [ -n "$DRY" ]; then echo "DRY: $*"; else "$@"; fi; }
cdp_ok() { curl -s -f -m 4 -o /dev/null "$CDP/json/version"; }
now=$(date +%s)

# true when service $1 may restart (last restart > MIN_GAP ago)
may_restart() { [ $((now - $(get "last_$1"))) -gt "$MIN_GAP" ]; }

reload_bots() {
  for b in $BOTS; do
    if run $SSH "$BOX" "BU_NAME=grok-$b BU_CDP_URL=http://127.0.0.1:9223 timeout 40 browser-harness --reload"; then
      log "reload $b ok"
    else
      log "reload $b FAILED (box unreachable?), stop reloads"; return
    fi
  done
}

if ! cdp_ok; then
  n=$(( $(get fail_chrome) + 1 )); put fail_chrome "$n"
  log "CDP down ($n consecutive)"
  if [ "$n" -ge 2 ]; then
    if may_restart chrome; then
      log "restart chrome"
      put last_chrome "$now"; put fail_chrome 0
      run launchctl kickstart -k "gui/$(id -u)/com.forge.grokbot-chrome"
      if [ -z "$DRY" ]; then
        i=0; while [ "$i" -lt 20 ] && ! cdp_ok; do sleep 2; i=$((i + 1)); done
      fi
      if [ -n "$DRY" ] || cdp_ok; then reload_bots; else log "CDP still down after restart, skip reloads"; fi
    else
      log "restart chrome skipped: rate limit (<${MIN_GAP}s since last)"
    fi
  fi
  exit 0
fi
put fail_chrome 0

# local CDP ok: can the box reach it through the tunnel?
if [ -n "${GROKBOT_BOX_CODE+x}" ]; then code="$GROKBOT_BOX_CODE"
else code=$($SSH "$BOX" 'curl -s -m 4 -o /dev/null -w %{http_code} http://127.0.0.1:9223/json/version' 2>/dev/null); fi
if [ "$code" = 200 ]; then put fail_tunnel 0; exit 0; fi
n=$(( $(get fail_tunnel) + 1 )); put fail_tunnel "$n"
log "box cannot reach CDP (code ${code:-none}, $n consecutive)"
if [ "$n" -ge 2 ]; then
  if may_restart tunnel; then
    log "restart tunnel"
    put last_tunnel "$now"; put fail_tunnel 0
    run launchctl kickstart -k "gui/$(id -u)/com.forge.grokbot-tunnel"
  else
    log "restart tunnel skipped: rate limit (<${MIN_GAP}s since last)"
  fi
fi
exit 0
