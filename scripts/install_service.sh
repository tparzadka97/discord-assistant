#!/bin/zsh
# Installs the bot as a background service that starts at login and restarts if it crashes.
set -e
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PLIST="$HOME/Library/LaunchAgents/com.assistant.discord.plist"
mkdir -p "$HOME/Library/LaunchAgents" "$ROOT/logs"
sed "s#__ROOT__#$ROOT#g" "$ROOT/launchd/com.assistant.discord.plist.template" > "$PLIST"
launchctl bootout "gui/$(id -u)/com.assistant.discord" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Installed. Logs: $ROOT/logs/bot.log"
echo "Restart:   launchctl kickstart -k gui/$(id -u)/com.assistant.discord"
echo "Stop:      launchctl bootout gui/$(id -u)/com.assistant.discord"
