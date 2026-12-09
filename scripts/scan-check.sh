#!/usr/bin/env bash
# Shows how many stocks the full scan covers and why:  bash ~/NexusMarkets/scripts/scan-check.sh
cd "$(dirname "$0")/.."
TOKEN="$(grep '^API_TOKEN=' .env | cut -d= -f2)"
curl -s -m 120 -H "Authorization: Bearer $TOKEN" localhost:8787/api/diag/scan | python3 -m json.tool
echo "== recent scan log"
sudo docker logs --since 6h nexusmarkets 2>&1 | grep -iE 'scan|nasdaq|screen' | tail -10
