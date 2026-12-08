#!/usr/bin/env bash
# Quick health check, run on the VPS:  bash ~/NexusMarkets/scripts/diag.sh
# Prints job status and which price sources answer. API keys are blanked out.
cd "$(dirname "$0")/.."
TOKEN="$(grep '^API_TOKEN=' .env | cut -d= -f2)"
echo "== jobs";   curl -s localhost:8787/api/health; echo
echo "== prices (can take up to 30 seconds)"; curl -s -m 90 -H "Authorization: Bearer $TOKEN" "localhost:8787/api/diag/prices?sym=${1:-SPY}"; echo
echo "== recent problems"
sudo docker logs --since 30m nexusmarkets 2>&1 | grep -iE 'error|warn|fail|no price' | tail -15
