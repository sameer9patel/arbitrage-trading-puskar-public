#!/usr/bin/env bash
# Docker deployment script for Pushkar Arbitrage Suite on srv2268139.
# Invoked by deploy/scripts/akp_remote_deploy.sh (or manually after backup_vps.sh).
#
# Safety guarantees:
#   - Validates ENV_FILE exists, PUSHKAR_API_TOKEN is set (>= 32 chars), and
#     LIVE_TRADING_ENABLED is NOT "true" before rebuilding anything.
#   - Never prints or exposes PUSHKAR_API_TOKEN on command-line arguments.
#   - Rebuilds and restarts ONLY the app service (--no-deps); never restarts
#     cryptoarb2-caddy-1 or any other compose project.
#   - Runs post-deploy smoke checks (health, PAPER-only lock, 401 unauth,
#     200 auth via stdin header, 403 LIVE rejection, Auto-Bot OFF, 404 /docs).
#   - Exits non-zero on any check failure so akp_remote_deploy.sh auto-rolls back.

set -euo pipefail

DEPLOY_DIR="${DEPLOY_DIR:-/docker/cryptoarb2}"
COMPOSE_FILE="${COMPOSE_FILE:-${DEPLOY_DIR}/docker-compose.yml}"
COMPOSE_PROJECT="${COMPOSE_PROJECT:-cryptoarb2}"
APP_SERVICE="${APP_SERVICE:-app}"
APP_CONTAINER="${APP_CONTAINER:-cryptoarb2-app-1}"
ENV_FILE="${ENV_FILE:-${DEPLOY_DIR}/.env}"
APP_PORT="${APP_PORT:-8888}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:${APP_PORT}/api/health}"
WAIT_SECONDS="${WAIT_SECONDS:-90}"
SKIP_POST_CHECKS="${SKIP_POST_CHECKS:-0}"
MIN_TOKEN_LEN="${MIN_TOKEN_LEN:-32}"

log() { printf '[deploy-vps %s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() { log "ERROR: $*"; exit 1; }

# Extract a single key's value from ENV_FILE without executing/sourcing it.
read_env_value() {
  local key="$1" file="$2" line val
  line="$(grep -E "^[[:space:]]*${key}=" "$file" | tail -n 1 || true)"
  [ -n "$line" ] || { printf ''; return 0; }
  val="${line#*=}"
  # Strip optional surrounding single/double quotes and CR
  val="${val%$'\r'}"
  if [[ "$val" == \"*\" && "$val" == *\" ]]; then
    val="${val:1:${#val}-2}"
  elif [[ "$val" == \'*\' && "$val" == *\' ]]; then
    val="${val:1:${#val}-2}"
  fi
  printf '%s' "$val"
}

# 1. Pre-flight safety checks (before touching any container)
[ -f "$COMPOSE_FILE" ] || die "COMPOSE_FILE not found: $COMPOSE_FILE"
[ -f "$ENV_FILE" ] || die "ENV_FILE not found: $ENV_FILE"
[ -r "$ENV_FILE" ] || die "ENV_FILE is not readable: $ENV_FILE"

API_TOKEN="$(read_env_value "PUSHKAR_API_TOKEN" "$ENV_FILE")"
if [ -z "$API_TOKEN" ]; then
  die "PUSHKAR_API_TOKEN is missing or empty in $ENV_FILE (protected endpoints would return HTTP 503)."
fi
if [ "${#API_TOKEN}" -lt "$MIN_TOKEN_LEN" ]; then
  die "PUSHKAR_API_TOKEN in $ENV_FILE is shorter than ${MIN_TOKEN_LEN} characters."
fi

LIVE_FLAG="$(read_env_value "LIVE_TRADING_ENABLED" "$ENV_FILE" | tr '[:upper:]' '[:lower:]')"
if [ "$LIVE_FLAG" = "true" ] || [ "$LIVE_FLAG" = "1" ] || [ "$LIVE_FLAG" = "yes" ]; then
  die "LIVE_TRADING_ENABLED must be false in $ENV_FILE (Phase 4 keeps strict PAPER-only mode)."
fi

command -v docker >/dev/null 2>&1 || die "docker is not installed or not on PATH"
command -v curl >/dev/null 2>&1 || die "curl is not installed or not on PATH"
command -v python3 >/dev/null 2>&1 || die "python3 is required for post-deploy JSON verification"

# 2. Validate Docker Compose configuration without mutating state
log "Validating compose configuration: $COMPOSE_FILE (project=$COMPOSE_PROJECT)"
docker compose -p "$COMPOSE_PROJECT" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" config --quiet \
  || die "docker compose config validation failed"

# Ensure APP_SERVICE exists in the compose file
if ! docker compose -p "$COMPOSE_PROJECT" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" config --services | grep -qx "$APP_SERVICE"; then
  die "Service '$APP_SERVICE' not found in $COMPOSE_FILE (override APP_SERVICE if named differently)"
fi

# 3. Build and recreate ONLY the app service (never restarts caddy or other stacks)
log "Building and restarting service '$APP_SERVICE' (--no-deps) in project '$COMPOSE_PROJECT'"
docker compose -p "$COMPOSE_PROJECT" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" \
  up -d --build --no-deps "$APP_SERVICE"

# 4. Wait for /api/health to respond 200
if [ "$SKIP_POST_CHECKS" = "1" ]; then
  log "SKIP_POST_CHECKS=1 set; skipping runtime HTTP smoke checks."
  exit 0
fi

BASE_URL="http://127.0.0.1:${APP_PORT}"
deadline=$(( $(date +%s) + WAIT_SECONDS ))
health_body=""
while :; do
  if health_body="$(curl -fsS --max-time 5 "$HEALTH_URL" 2>/dev/null)"; then
    break
  fi
  if [ "$(date +%s)" -ge "$deadline" ]; then
    die "Health endpoint did not return 200 within ${WAIT_SECONDS}s: $HEALTH_URL"
  fi
  sleep 2
done

# 5. Verify PAPER-only lock on /api/health
python3 - "$health_body" <<'PY' || die "Health payload failed PAPER-only verification"
import json, sys
data = json.loads(sys.argv[1])
assert data.get("status") == "ok", f"bad status: {data}"
assert data.get("mode") == "PAPER", f"bad mode: {data}"
assert data.get("is_live") is False, f"is_live must be False: {data}"
assert data.get("paper_only_lock") is True, f"paper_only_lock must be True: {data}"
PY
log "Health check OK: PAPER-only lock active"

# 6. Verify unauthenticated /api/config returns 401
unauth_code="$(curl -sS --max-time 5 -o /dev/null -w '%{http_code}' "${BASE_URL}/api/config")"
[ "$unauth_code" = "401" ] || die "Expected HTTP 401 for unauthenticated /api/config, got ${unauth_code}"
log "Unauthenticated /api/config returned HTTP 401 (expected)"

# 7. Verify authenticated /api/config returns 200 (token sent via stdin, never argv)
auth_body="$(printf 'X-API-Token: %s\n' "$API_TOKEN" | curl -sS --max-time 5 -H @- -w '\n%{http_code}' "${BASE_URL}/api/config")"
auth_code="$(printf '%s\n' "$auth_body" | tail -n 1)"
auth_json="$(printf '%s\n' "$auth_body" | sed '$d')"
[ "$auth_code" = "200" ] || die "Expected HTTP 200 for authenticated /api/config, got ${auth_code}"
python3 - "$auth_json" <<'PY' || die "Authenticated /api/config failed PAPER-only check"
import json, sys
data = json.loads(sys.argv[1])
assert data.get("live_trading_enabled") is False
assert data.get("paper_only_lock") is True
assert data.get("trading_mode") == "PAPER"
PY
log "Authenticated /api/config returned HTTP 200 (PAPER-only verified)"

# 8. Verify LIVE mode switch via API is blocked with HTTP 403
live_code="$(printf 'X-API-Token: %s\nContent-Type: application/json\n' "$API_TOKEN" | \
  curl -sS --max-time 5 -o /dev/null -w '%{http_code}' -X POST -H @- \
  -d '{"target_mode":"LIVE","confirmation_phrase":"ENABLE LIVE TRADING"}' \
  "${BASE_URL}/api/trading/mode")"
[ "$live_code" = "403" ] || die "Expected HTTP 403 when attempting LIVE mode switch, got ${live_code}"
log "LIVE mode switch rejected with HTTP 403 (expected)"

# 9. Verify Auto-Bot starts OFF and PAPER-only
bot_body="$(printf 'X-API-Token: %s\n' "$API_TOKEN" | curl -sS --max-time 5 -H @- -w '\n%{http_code}' "${BASE_URL}/api/bot/status")"
bot_code="$(printf '%s\n' "$bot_body" | tail -n 1)"
bot_json="$(printf '%s\n' "$bot_body" | sed '$d')"
[ "$bot_code" = "200" ] || die "Expected HTTP 200 for /api/bot/status, got ${bot_code}"
python3 - "$bot_json" <<'PY' || die "Auto-Bot verification failed (must be OFF and PAPER-only)"
import json, sys
data = json.loads(sys.argv[1])
assert data.get("running") is False, f"bot running: {data}"
assert data.get("config", {}).get("enabled") is False, f"bot enabled: {data}"
assert data.get("config", {}).get("live_mode") is False, f"bot live_mode: {data}"
PY
log "Auto-Bot verified OFF and PAPER-only"

# 10. Verify FastAPI docs are disabled (HTTP 404)
docs_code="$(curl -sS --max-time 5 -o /dev/null -w '%{http_code}' "${BASE_URL}/docs")"
[ "$docs_code" = "404" ] || die "Expected HTTP 404 for /docs, got ${docs_code}"
log "FastAPI /docs disabled (HTTP 404)"

log "DEPLOY OK: ${APP_CONTAINER} healthy and passed all Phase 4 safety checks"
