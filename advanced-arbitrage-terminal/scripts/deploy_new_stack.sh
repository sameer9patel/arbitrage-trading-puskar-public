#!/usr/bin/env bash
# AAT-only deploy. Run ON THE VPS by an operator, from /opt/advanced-arbitrage-terminal.
# This script touches ONLY the `advanced-arbitrage-terminal` compose project.
set -euo pipefail
cd "$(dirname "$0")/.."

echo "== Pre-flight: this must not collide with or stop the existing Pushkar stack =="
docker ps --format '{{.Names}}\t{{.Ports}}'   # record existing containers; do not stop any
ss -lntp | grep -E ':(18101|18102)\b' && { echo "Ports 18101/18102 already in use - stop and inspect."; exit 1; } || true
test -f .env || { echo "Missing AAT .env (create from .env.example on the VPS with a strong AAT_DB_PASSWORD)."; exit 1; }
grep -q '^AAT_ADMIN_TOKEN=.\+' .env || { echo "AAT_ADMIN_TOKEN must be set (long random value) in .env — production fails closed without it."; exit 1; }
grep -q '^AAT_DB_PASSWORD=change-me' .env && { echo "AAT_DB_PASSWORD is still the placeholder — set a strong random password in .env."; exit 1; } || true

echo "== Build + start AAT only =="
docker compose -p advanced-arbitrage-terminal up -d --build
docker compose -p advanced-arbitrage-terminal ps

echo "== Health =="
curl -fsS http://127.0.0.1:18101/health
echo
echo "Then add the Caddy block in infrastructure/CADDY_SNIPPET.md (after backing up),"
echo "create DNS A record advanced-arbitrage -> VPS IP, and verify HTTPS + old subdomains."
