#!/usr/bin/env bash
# AAT rollback: removes ONLY the AAT stack + its routes. Never touches Pushkar.
set -euo pipefail
cd "$(dirname "$0")/.."

echo "AAT uses its own Cloudflare Tunnel (never Pushkar Caddy). If tunnel/DNS were activated:"
echo " 1) Remove the tunnel public hostname in Cloudflare (operator step)"
echo " 2) Restore Hostinger DNS: advanced-arbitrage A -> 191.215.48.210"
echo "Then stop the AAT project:"
docker compose -p advanced-arbitrage-terminal down
echo "Volumes aat-pgdata/aat-redisdata are preserved. To delete them too (destructive):"
echo "  docker volume rm advanced-arbitrage-terminal_aat-pgdata advanced-arbitrage-terminal_aat-redisdata"
echo "Verify the existing Pushkar containers/subdomains are still up afterwards."
