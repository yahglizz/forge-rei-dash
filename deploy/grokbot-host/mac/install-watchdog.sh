#!/bin/sh
# Install the grokbot watchdog LaunchAgent. Run from this folder. Not run automatically.
#   sh install-watchdog.sh            install (or reinstall)
#   sh install-watchdog.sh uninstall  remove
# The script is copied to the internal disk because launchd cannot read /Volumes/AgentDrive.
set -e
D="$HOME/Library/Application Support/forge-grokbot"
P="$HOME/Library/LaunchAgents/com.forge.grokbot-watchdog.plist"
U="gui/$(id -u)"
here=$(cd "$(dirname "$0")" && pwd)

launchctl bootout "$U/com.forge.grokbot-watchdog" 2>/dev/null || true
if [ "$1" = uninstall ]; then
  rm -f "$P" "$D/grokbot-watchdog.sh"
  echo "watchdog removed (state and logs left in place)"; exit 0
fi

mkdir -p "$D" "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
cp "$here/grokbot-watchdog.sh" "$D/grokbot-watchdog.sh"
sed "s|__HOME__|$HOME|g" "$here/com.forge.grokbot-watchdog.plist" > "$P"
plutil -lint "$P"
launchctl bootstrap "$U" "$P"
echo "watchdog installed; log: $HOME/Library/Logs/grokbot-watchdog.out"
