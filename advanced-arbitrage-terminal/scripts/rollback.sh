#!/usr/bin/env bash
# AAT rollback: removes ONLY the AAT stack + its routes. Never touches Pushkar.
#
# Current production architecture (Phase 4Q): public traffic reaches AAT via
# the EXISTING Pushkar Caddy container (cryptoarb2 project, container
# cryptoarb2-caddy-1) reverse-proxying
#   advanced-arbitrage.akpterminal.tech -> 172.21.0.1:18102 (aat-frontend).
# The Cloudflare Tunnel connector (aat-cloudflared) is defined in the AAT
# compose file but is NOT active (profile-gated, empty token) — there is no
# tunnel hostname to remove in this deployment.
set -euo pipefail
cd "$(dirname "$0")/.."

echo "Step 1 (operator, on the VPS): withdraw the AAT route from the existing Pushkar Caddy."
echo "  The live Caddyfile inside cryptoarb2-caddy-1 contains one AAT block:"
echo "      advanced-arbitrage.akpterminal.tech { reverse_proxy 172.21.0.1:18102 }"
echo "  Remove ONLY that block from the live Caddyfile, then validate and reload"
echo "  (never recreate/restart the Caddy container for this):"
echo "      # take a fresh backup first, e.g.:"
echo "      #   docker cp cryptoarb2-caddy-1:/etc/caddy/Caddyfile /docker/cryptoarb2/Caddyfile.live.bak-\$(date +%Y%m%d%H%M%S)"
echo "      docker exec cryptoarb2-caddy-1 caddy validate --config /etc/caddy/Caddyfile"
echo "      docker exec cryptoarb2-caddy-1 caddy reload --config /etc/caddy/Caddyfile"
echo "  Emergency alternative: restore the pre-AAT-route backup"
echo "  /docker/cryptoarb2/Caddyfile.live.bak-20261215175823 the same way"
echo "  (restores the original three routes exactly; validate before reload)."
echo "  All other Pushkar/Atlas/ATLATAIV1 blocks must remain byte-identical."
echo
echo "Step 2: stop ONLY the AAT project (volumes preserved):"
docker compose -p advanced-arbitrage-terminal down
echo
echo "DNS: the advanced-arbitrage A record (-> VPS) is left unchanged by this script;"
echo "remove or repoint it in Hostinger DNS only as a separate operator decision."
echo "Cloudflare Tunnel: not in use — nothing to remove. (If the tunnel profile is"
echo "ever activated, also remove its public hostname in Cloudflare first.)"
echo "Volumes aat-pgdata/aat-redisdata are preserved. To delete them too (destructive):"
echo "  docker volume rm advanced-arbitrage-terminal_aat-pgdata advanced-arbitrage-terminal_aat-redisdata"
echo "Verify the existing Pushkar containers/subdomains are still up afterwards."
