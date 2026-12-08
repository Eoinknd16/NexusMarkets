#!/usr/bin/env bash
# One-shot setup for NexusMarkets on the VPS:
#   ssh -t ... "curl -fsSL https://raw.githubusercontent.com/Eoinknd16/NexusMarkets/main/scripts/install.sh | bash -s -- clashpointgames.com"
#
# 1. clones/updates the code in ~/NexusMarkets
# 2. writes .env (random API token) if there isn't one, asking for your email for SEC
# 3. starts it in Docker, listening on 127.0.0.1:8787 only
# 4. adds https://<domain>/markets/ to your existing web server (nginx, Caddy or Apache),
#    so no new port has to be opened. The old config is backed up first and put back
#    if the web server rejects the change.
set -euo pipefail

DOMAIN="${1:-clashpointgames.com}"
DIR="$HOME/NexusMarkets"
REPO="https://github.com/Eoinknd16/NexusMarkets.git"
say() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m!! %s\033[0m\n' "$*"; }
ask() { local v=""; if [ -r /dev/tty ]; then read -r -p "$1" v < /dev/tty || true; fi; printf '%s' "$v"; }

command -v docker >/dev/null || { echo "Docker isn't installed on this server."; exit 1; }
if docker compose version >/dev/null 2>&1; then DC="docker compose"; else DC="docker-compose"; fi
SUDO=""; [ "$(id -u)" -ne 0 ] && SUDO="sudo"
DOCKER="docker"; docker ps >/dev/null 2>&1 || { DOCKER="$SUDO docker"; DC="$SUDO $DC"; }

say "Getting the code"
if [ -d "$DIR/.git" ]; then git -C "$DIR" pull --ff-only; else git clone "$REPO" "$DIR"; fi
cd "$DIR"

if [ ! -f .env ]; then
  say "Creating .env"
  cp .env.example .env
  TOKEN="$(openssl rand -hex 24 2>/dev/null || head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  sed -i "s|^API_TOKEN=.*|API_TOKEN=$TOKEN|" .env
  EMAIL="$(ask 'Email for SEC requests (they ask every tool to identify itself): ')"
  NAME="$(ask 'Your name: ')"
  [ -n "$EMAIL" ] && sed -i "s|^SEC_USER_AGENT=.*|SEC_USER_AGENT=${NAME:-NexusMarkets} $EMAIL|" .env
  BARGO="$(ask 'Bargo API key (Enter to skip, add later): ')"
  [ -n "$BARGO" ] && sed -i "s|^BARGO_API_KEY=.*|BARGO_API_KEY=$BARGO|" .env
fi
grep -q '^SEC_USER_AGENT=.*@' .env || warn "SEC_USER_AGENT has no email yet: insiders and funds stay off until you add one to $DIR/.env"

say "Starting the server (local only, port 8787)"
sed -i 's|- "8787:8787"|- "127.0.0.1:8787:8787"|' docker-compose.yml
$DC up -d --build

for i in $(seq 1 30); do curl -fs http://127.0.0.1:8787/api/health >/dev/null && break; sleep 2; done
curl -fs http://127.0.0.1:8787/api/health >/dev/null || { warn "Server didn't answer; see: $DC logs"; exit 1; }

say "Adding https://$DOMAIN/markets/ to the web server"
LISTENER="$($SUDO ss -ltnp 2>/dev/null | grep -E ':443\s' | head -1 || true)"
PROXIED=0
BK="$DIR/backups"; mkdir -p "$BK"
python_edit() { # $1 = kind, $2 = file
  $SUDO python3 "$DIR/scripts/proxy_edit.py" "$1" "$2" "$DOMAIN"
}
if echo "$LISTENER" | grep -q nginx; then
  $SUDO mkdir -p /etc/nginx/snippets
  $SUDO tee /etc/nginx/snippets/nexusmarkets.conf >/dev/null <<'EOF'
location /markets/ {
    proxy_pass http://127.0.0.1:8787/;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 120s;
}
EOF
  # Every file nginx actually loads (nginx.conf, sites-enabled, conf.d, anything included).
  FILES="$($SUDO nginx -T 2>/dev/null | sed -n 's/^# configuration file \(.*\):$/\1/p' | sort -u \
           | while read -r F; do $SUDO grep -qE "server_name[^;]*\b$DOMAIN\b" "$F" 2>/dev/null && echo "$F"; done || true)"
  for MODE in nginx nginx-any; do   # an HTTPS block first; else the plain one
    for F in $FILES; do
      FILE="$(readlink -f "$F")"; $SUDO cp "$FILE" "$BK/$(basename "$FILE").bak"
      if python_edit "$MODE" "$FILE" 2>/dev/null; then
        if $SUDO nginx -t 2>/dev/null; then $SUDO systemctl reload nginx; PROXIED=1; break 2
        else $SUDO cp "$BK/$(basename "$FILE").bak" "$FILE"; warn "nginx didn't accept the change to $FILE; put the old config back."; fi
      fi
    done
  done
  if [ "$PROXIED" != 1 ]; then
    warn "Couldn't find an nginx site for $DOMAIN. What nginx has loaded:"
    $SUDO nginx -T 2>/dev/null | grep -E '^# configuration file|^\s*(server_name|listen|proxy_pass)\b' | sed 's/^/    /'
    echo "  Docker containers using ports 80/443:"; $DOCKER ps --format '    {{.Names}}  {{.Ports}}' | grep -E ':(80|443)->' || echo "    none"
  fi
elif echo "$LISTENER" | grep -q caddy; then
  FILE=/etc/caddy/Caddyfile; $SUDO cp "$FILE" "$BK/$(basename "$FILE").bak"
  if python_edit caddy "$FILE" && $SUDO caddy validate --config "$FILE" --adapter caddyfile >/dev/null 2>&1; then $SUDO systemctl reload caddy; PROXIED=1
  else $SUDO cp "$BK/$(basename "$FILE").bak" "$FILE"; warn "Caddy didn't accept the change; put the old config back."; fi
elif echo "$LISTENER" | grep -qE 'apache2|httpd'; then
  FILE="$($SUDO grep -rlE "ServerName\s+$DOMAIN" /etc/apache2/sites-enabled 2>/dev/null | xargs -r $SUDO grep -l '443' | head -1 || true)"
  if [ -n "$FILE" ]; then
    FILE="$(readlink -f "$FILE")"; $SUDO cp "$FILE" "$BK/$(basename "$FILE").bak"; $SUDO a2enmod -q proxy proxy_http >/dev/null
    if python_edit apache "$FILE" && $SUDO apache2ctl configtest 2>/dev/null; then $SUDO systemctl reload apache2; PROXIED=1
    else $SUDO cp "$BK/$(basename "$FILE").bak" "$FILE"; warn "Apache didn't accept the change; put the old config back."; fi
  else warn "Couldn't find the Apache config for $DOMAIN on port 443."; fi
else
  warn "Port 443 is served by something I don't know how to edit:"; echo "$LISTENER"
fi

TOKEN="$(grep '^API_TOKEN=' .env | cut -d= -f2)"
URL=""
if [ "$PROXIED" = 1 ]; then
  sleep 2
  for U in "https://$DOMAIN/markets" "http://$DOMAIN/markets"; do
    # Must be the NexusMarkets server's own JSON, not the website's page.
    curl -fs "$U/api/health" 2>/dev/null | grep -q '"ok":true' && { URL="$U"; break; }
  done
fi
if [ -n "$URL" ]; then
  say "Done. In Nexus > Markets > settings:"
  echo "  Server address: $URL"
  echo "  API token:      $TOKEN"
else
  say "The server is running, but $DOMAIN/markets isn't reachable yet."
  echo "  Copy everything above this line back to Claude to finish it off."
  echo "  API token: $TOKEN"
fi
