#!/bin/sh
# Dry-run test for grokbot-watchdog.sh. No launchctl, no ssh, no real Chrome.
#   sh test_watchdog.sh
here=$(cd "$(dirname "$0")" && pwd)
W="$here/grokbot-watchdog.sh"
T=$(mktemp -d "${TMPDIR:-/tmp}/wdtest.XXXXXX")
mkdir -p "$T/srv/json" && echo '{}' > "$T/srv/json/version"
PORT=$(python3 -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1])')
python3 -m http.server "$PORT" --bind 127.0.0.1 --directory "$T/srv" >/dev/null 2>&1 &
SRV=$!
trap 'kill $SRV 2>/dev/null; rm -rf "$T"' EXIT
sleep 1
GOOD="http://127.0.0.1:$PORT"; BAD="http://127.0.0.1:1"
fail=0
check() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1 (got '$2', want '$3')"; fail=1; fi; }
wd() { GROKBOT_DRY_RUN=1 GROKBOT_STATE_DIR="$T/state" GROKBOT_CDP_URL="$1" sh "$W" 2>&1; }
count() { printf '%s\n' "$1" | grep -c "$2"; }

# (i) healthy -> no commands, counters reset (box check faked OK)
rm -rf "$T/state"; mkdir -p "$T/state"; echo 1 > "$T/state/fail_chrome"
out=$(GROKBOT_BOX_CODE=200 wd "$GOOD")
check "healthy: no DRY commands" "$(count "$out" DRY)" 0
check "healthy: chrome counter reset" "$(cat "$T/state/fail_chrome")" 0

# (ii) down once -> counter 1, no restart
rm -rf "$T/state"
out=$(wd "$BAD")
check "down x1: counter 1" "$(cat "$T/state/fail_chrome")" 1
check "down x1: no restart" "$(count "$out" DRY)" 0

# (iii) down twice -> kickstart + six reloads
out=$(wd "$BAD")
check "down x2: one chrome kickstart" "$(count "$out" 'DRY: launchctl kickstart -k .*grokbot-chrome')" 1
check "down x2: six harness reloads" "$(count "$out" 'DRY: ssh .*browser-harness --reload')" 6
echo "$out" | sed 's/^/     /' | head -3

# (iv) down again within 5 min -> rate limited
wd "$BAD" >/dev/null
out=$(wd "$BAD")
check "rate limit: no restart" "$(count "$out" DRY)" 0
check "rate limit: logged" "$(count "$out" 'rate limit')" 1
# window passed -> restarts again
echo 1 > "$T/state/last_chrome"
out=$(wd "$BAD")
check "after window: restarts" "$(count "$out" 'DRY: launchctl kickstart -k .*grokbot-chrome')" 1

# (v) CDP ok, box unreachable twice -> tunnel kickstart
rm -rf "$T/state"
out=$(GROKBOT_BOX_CODE=000 wd "$GOOD")
check "box down x1: no restart" "$(count "$out" DRY)" 0
out=$(GROKBOT_BOX_CODE=000 wd "$GOOD")
check "box down x2: tunnel kickstart" "$(count "$out" 'DRY: launchctl kickstart -k .*grokbot-tunnel')" 1
out=$(GROKBOT_BOX_CODE=000 wd "$GOOD"; GROKBOT_BOX_CODE=000 wd "$GOOD")
check "tunnel rate limited" "$(count "$out" DRY)" 0

[ "$fail" = 0 ] && echo "ALL PASS" || echo "SOME FAILED"
exit "$fail"
