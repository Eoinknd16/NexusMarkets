#!/usr/bin/env bash
# One-time: makes the server update itself from GitHub every 10 minutes.
DIR="$(cd "$(dirname "$0")/.." && pwd)"
chmod +x "$DIR/scripts/auto-update.sh"
LINE="*/10 * * * * $DIR/scripts/auto-update.sh >> $HOME/nexusmarkets-update.log 2>&1"
( crontab -l 2>/dev/null | grep -v 'scripts/auto-update.sh'; echo "$LINE" ) | crontab -
echo "Auto-update is on: the server checks GitHub every 10 minutes. Log: ~/nexusmarkets-update.log"
