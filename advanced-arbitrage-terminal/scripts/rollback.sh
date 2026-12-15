#!/usr/bin/env bash
# AAT rollback: removes ONLY the AAT stack + its routes. Never touches Pushkar.
set -euo pipefail
cd "$(dirname "$0")/.."

echo "Remove the advanced-arbitrage site block from Caddy and reload (operator step), then:"
docker compose -p advanced-arbitrage-terminal down
echo "Volumes aat-pgdata/aat-redisdata are preserved. To delete them too (destructive):"
echo "  docker volume rm advanced-arbitrage-terminal_aat-pgdata advanced-arbitrage-terminal_aat-redisdata"
echo "Verify the existing Pushkar containers/subdomains are still up afterwards."
