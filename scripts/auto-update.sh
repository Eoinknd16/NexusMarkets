#!/usr/bin/env bash
# Pulls new NexusMarkets code from GitHub and rebuilds when there is any. Run by cron every 10 minutes
# (set up once with scripts/install-autoupdate.sh). Logs to ~/nexusmarkets-update.log.
cd "$(dirname "$0")/.." || exit 1
git fetch -q origin main || exit 0
if [ "$(git rev-parse HEAD)" != "$(git rev-parse origin/main)" ]; then
  echo "$(date -Is) updating to $(git rev-parse --short origin/main)"
  git pull -q --ff-only origin main && sudo docker compose up -d --build >/dev/null 2>&1 && echo "$(date -Is) done"
fi
