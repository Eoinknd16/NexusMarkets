#!/usr/bin/env bash
# Shows how HTTPS is served for a domain: the certificate chain clients receive, which program
# listens on 443, and where nginx's certificate settings are. Changes nothing.
#   bash ~/NexusMarkets/scripts/tls-check.sh clashpointgames.com
D="${1:-clashpointgames.com}"
echo "== certificates sent for $D (should be 4 for a Let's Encrypt YE1/YR1 certificate)"
echo | openssl s_client -connect "$D:443" -servername "$D" -showcerts 2>/dev/null | grep -E '^ *[0-9]+ s:|^ *i:'
echo "== listening on 443"
sudo ss -ltnp | grep -E ':443\s' || echo "  nothing"
echo "== docker containers publishing 80/443"
sudo docker ps --format '{{.Names}}  {{.Ports}}' | grep -E ':(80|443)->' || echo "  none"
echo "== nginx certificate settings (all loaded files)"
sudo nginx -T 2>/dev/null | grep -nE '^# configuration file|ssl_certificate|server_name|listen .*443' | grep -B2 -A3 -i "$D" | head -40
echo "== certbot certificates"
sudo certbot certificates 2>/dev/null | grep -E 'Certificate Name|Domains|Expiry|Certificate Path' | head -30
