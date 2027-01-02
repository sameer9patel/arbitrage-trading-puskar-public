#!/usr/bin/env bash
# Docker deployment script for Pushkar Arbitrage Suite on srv2268139.
# Invoked by deploy/scripts/akp_remote_deploy.sh (or manually after backup_vps.sh).
#
# Safety guarantees:
#   - Strict .env parsing (whitespace, export prefix, quotes, inline # comments,
#     duplicate LIVE_TRADING_ENABLED detection). Rejects all unsafe LIVE values
#     (only empty/unset, false, 0, no, off are allowed).
#   - Refuses HOST=127.0.0.1/localhost/::1 inside Docker unless ALLOW_LOOPBACK_HOST=1
#     (container must bind 0.0.0.0:8888; restrict host port publishing to 127.0.0.1).
#   - Validates PUSHKAR_API_TOKEN is set (>= 32 chars, no control chars) and checks
#     Caddy container env has a matching token SHA-256 without printing any secret.
#   - Captures and tags the currently running Docker image BEFORE rebuilding.
#   - Rebuilds and restarts ONLY the app service (--no-deps); never restarts
#     cryptoarb2-caddy-1 or any other compose project.
#   - Automatically restores the exact previous Docker image (no rebuild) if the
#     build, startup, or post-deploy checks fail (manual or automated deploys).
#   - Supports ROLLBACK_ONLY=1 to restore the saved known-good image directly.
#   - Supports host loopback OR internal-only Docker probing (CHECK_TRANSPORT=auto).
#   - Never prints or exposes PUSHKAR_API_TOKEN on command-line arguments.

set -euo pipefail
umask 077

DEPLOY_DIR="${DEPLOY_DIR:-/docker/cryptoarb2}"
COMPOSE_FILE="${COMPOSE_FILE:-${DEPLOY_DIR}/docker-compose.yml}"
COMPOSE_PROJECT="${COMPOSE_PROJECT:-cryptoarb2}"
APP_SERVICE="${APP_SERVICE:-app}"
APP_CONTAINER="${APP_CONTAINER:-cryptoarb2-app-1}"
CADDY_CONTAINER="${CADDY_CONTAINER:-cryptoarb2-caddy-1}"
ENV_FILE="${ENV_FILE:-${DEPLOY_DIR}/.env}"
BACKUP_DIR="${BACKUP_DIR:-/docker/backups/cryptoarb2}"
ROLLBACK_META_FILE="${ROLLBACK_META_FILE:-${BACKUP_DIR}/LAST_GOOD_IMAGE}"
APP_PORT="${APP_PORT:-8888}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:${APP_PORT}/api/health}"
WAIT_SECONDS="${WAIT_SECONDS:-90}"
SKIP_POST_CHECKS="${SKIP_POST_CHECKS:-0}"
MIN_TOKEN_LEN="${MIN_TOKEN_LEN:-32}"
CHECK_TRANSPORT="${CHECK_TRANSPORT:-auto}"     # auto | host | docker
CHECK_CADDY_ENV="${CHECK_CADDY_ENV:-auto}"     # auto | 1 | 0
ALLOW_LOOPBACK_HOST="${ALLOW_LOOPBACK_HOST:-0}"
ROLLBACK_ONLY="${ROLLBACK_ONLY:-0}"
APPROVED_LEGACY_SHA="21ddbb591caa206ff57f82bcba7322b63dff8d2b"
ALLOW_LEGACY_ROLLBACK="${ALLOW_LEGACY_ROLLBACK:-0}"
ROLLBACK_TARGET_SHA="${ROLLBACK_TARGET_SHA:-}"
PREV_GIT_SHA="${PREV_GIT_SHA:-}"
# Internal flag used by trap to avoid recursive rollback
IN_ROLLBACK=0
DEPLOY_MUTATED=0
PREV_IMAGE_ID=""
PREV_IMAGE_REF=""
ROLLBACK_TARGET_REF=""
PREV_IMAGE_GIT_SHA=""
ROLLBACK_TAG=""
ACTIVE_TRANSPORT=""

log() { printf '[deploy-vps %s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() { log "ERROR: $*"; exit 1; }

# Strictly parse a key from ENV_FILE without executing/sourcing it.
# Prints a single sanitized value (last occurrence), rejects unclosed quotes,
# and rejects duplicate/conflicting entries when STRICT_UNIQUE=1.
# For multi-line safety checks, use parse_env_strict via python3.
parse_env_json() {
  python3 - "$1" <<'PY'
import json, re, sys

path = sys.argv[1]
result = {}
duplicates = {}
line_re = re.compile(r'^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$')

with open(path, "r", encoding="utf-8", errors="strict") as f:
    for lineno, raw in enumerate(f, 1):
        stripped = raw.rstrip("\r\n")
        if not stripped.strip() or stripped.lstrip().startswith("#"):
            continue
        m = line_re.match(stripped)
        if not m:
            continue
        key, rhs = m.group(1), m.group(2)
        rhs_l = rhs.lstrip()
        val = ""
        if rhs_l.startswith(('"', "'")):
            quote = rhs_l[0]
            end_idx = -1
            escaped = False
            for idx in range(1, len(rhs_l)):
                ch = rhs_l[idx]
                if quote == '"' and ch == '\\' and not escaped:
                    escaped = True
                    continue
                if ch == quote and not escaped:
                    end_idx = idx
                    break
                escaped = False
            if end_idx == -1:
                sys.stderr.write(f"Unclosed quote for {key} on line {lineno}\n")
                sys.exit(2)
            trailing = rhs_l[end_idx + 1:].strip()
            if trailing and not trailing.startswith("#"):
                sys.stderr.write(f"Unexpected trailing characters after quoted value for {key} on line {lineno}\n")
                sys.exit(2)
            val = rhs_l[1:end_idx]
        else:
            # Strip inline comment when preceded by whitespace (or whole value starts with #)
            if rhs_l.startswith("#"):
                val = ""
            else:
                parts = re.split(r'\s+#', rhs_l, maxsplit=1)
                val = parts[0].strip()

        if any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
            sys.stderr.write(f"Control character not allowed in {key} on line {lineno}\n")
            sys.exit(2)

        if key in result and result[key] != val:
            duplicates.setdefault(key, []).append(lineno)
        result[key] = val

print(json.dumps({"values": result, "conflicts": duplicates}))
PY
}

get_env_field() {
  local json_blob="$1" key="$2"
  python3 - "$json_blob" "$key" <<'PY'
import json, sys
data = json.loads(sys.argv[1])
print(data["values"].get(sys.argv[2], ""), end="")
PY
}

has_env_conflict() {
  local json_blob="$1" key="$2"
  python3 - "$json_blob" "$key" <<'PY'
import json, sys
data = json.loads(sys.argv[1])
sys.exit(0 if sys.argv[2] in data["conflicts"] else 1)
PY
}

validate_live_flag() {
  local raw="$1" lowered
  lowered="$(printf '%s' "$raw" | tr '[:upper:]' '[:lower:]' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
  case "$lowered" in
    ""|"false"|"0"|"no"|"off")
      return 0
      ;;
    *)
      die "Unsafe LIVE_TRADING_ENABLED value '${raw}' in ${ENV_FILE}. Only false/0/no/off (or unset) is permitted."
      ;;
  esac
}

validate_host_binding() {
  local raw="$1" lowered
  lowered="$(printf '%s' "$raw" | tr '[:upper:]' '[:lower:]' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
  if [ "$ALLOW_LOOPBACK_HOST" = "1" ]; then
    return 0
  fi
  case "$lowered" in
    ""|"127.0.0.1"|"localhost"|"::1")
      die "HOST='${raw}' (empty or loopback) in ${ENV_FILE} binds 127.0.0.1 inside the container (server.py defaults unset HOST to 127.0.0.1), blocking Caddy (cryptoarb2-caddy-1 -> ${APP_CONTAINER}:${APP_PORT}) and host port forwarding. Set HOST=0.0.0.0 in ${ENV_FILE} and keep compose ports restricted to '127.0.0.1:${APP_PORT}:${APP_PORT}' (or internal-only). Override with ALLOW_LOOPBACK_HOST=1 only if intentional."
      ;;
  esac
}

is_taggable_image_ref() {
  local ref="$1" lowered
  [ -n "$ref" ] || return 1
  # Disallow whitespace and digest references (repo@sha256:...)
  case "$ref" in
    *@*|*[[:space:]]*) return 1 ;;
  esac
  # Disallow bare image IDs / digest-algorithm names (sha256:...)
  lowered="$(printf '%s' "$ref" | tr '[:upper:]' '[:lower:]')"
  case "$lowered" in
    sha256:*|sha512:*) return 1 ;;
  esac
  return 0
}

is_approved_legacy_sha() {
  local sha
  sha="$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
  [ "$sha" = "$APPROVED_LEGACY_SHA" ] || [ "$sha" = "21ddbb5" ]
}

resolve_compose_service_image() {
  local cfg_json
  cfg_json="$(docker compose -p "$COMPOSE_PROJECT" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" config --format json 2>/dev/null || true)"
  [ -n "$cfg_json" ] || return 0
  python3 - "$cfg_json" "$APP_SERVICE" <<'PY' 2>/dev/null || true
import json, sys
try:
    data = json.loads(sys.argv[1])
    img = (data.get("services") or {}).get(sys.argv[2], {}).get("image") or ""
    print(img, end="")
except Exception:
    pass
PY
}

# Print "<code>\n<body>" using either host loopback curl or docker exec python.
# Reads optional X-API-Token from stdin (never passed on CLI argv).
http_probe() {
  local method="$1" path="$2" body="${3:-}" send_auth="${4:-0}" transport="${5:-$ACTIVE_TRANSPORT}"
  local url="http://127.0.0.1:${APP_PORT}${path}"

  if [ "$transport" = "host" ]; then
    local headers=""
    if [ "$send_auth" = "1" ]; then
      headers="$(printf 'X-API-Token: %s' "$API_TOKEN")"
    fi
    if [ -n "$body" ]; then
      if [ -n "$headers" ]; then
        headers="${headers}"$'\n'"Content-Type: application/json"
      else
        headers="Content-Type: application/json"
      fi
      printf '%s\n' "$headers" | curl -sS --max-time 5 -X "$method" -H @- -d "$body" -w '\n%{http_code}' "$url"
    elif [ "$send_auth" = "1" ]; then
      printf '%s\n' "$headers" | curl -sS --max-time 5 -X "$method" -H @- -w '\n%{http_code}' "$url"
    else
      curl -sS --max-time 5 -X "$method" -w '\n%{http_code}' "$url"
    fi
    return $?
  fi

  # Docker internal probe (works even when host port 8888 is NOT published).
  # Use `python3 -c` so the heredoc does NOT overwrite piped stdin carrying X-API-Token.
  local py_in="" py_code=""
  if [ "$send_auth" = "1" ]; then
    py_in="$API_TOKEN"
  fi
  py_code='import sys, urllib.error, urllib.request
method, url, body, send_auth = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
headers = {}
if send_auth == "1":
    headers["X-API-Token"] = sys.stdin.read()
data = None
if body:
    data = body.encode("utf-8")
    headers["Content-Type"] = "application/json"
req = urllib.request.Request(url, data=data, headers=headers, method=method)
try:
    with urllib.request.urlopen(req, timeout=5) as resp:
        sys.stdout.write(resp.read().decode("utf-8", errors="replace"))
        sys.stdout.write(f"\n{resp.status}")
except urllib.error.HTTPError as e:
    sys.stdout.write(e.read().decode("utf-8", errors="replace"))
    sys.stdout.write(f"\n{e.code}")'
  printf '%s' "$py_in" | docker exec -i "$APP_CONTAINER" python3 -c "$py_code" "$method" "$url" "$body" "$send_auth"
}

detect_transport() {
  case "$CHECK_TRANSPORT" in
    host)
      ACTIVE_TRANSPORT="host"
      return 0
      ;;
    docker)
      ACTIVE_TRANSPORT="docker"
      return 0
      ;;
    auto)
      if curl -fsS --max-time 2 "$HEALTH_URL" >/dev/null 2>&1 || \
         curl -fsS --max-time 2 "http://127.0.0.1:${APP_PORT}/" >/dev/null 2>&1; then
        ACTIVE_TRANSPORT="host"
      else
        ACTIVE_TRANSPORT="docker"
      fi
      log "Using probe transport: ${ACTIVE_TRANSPORT}"
      return 0
      ;;
    *)
      die "CHECK_TRANSPORT must be auto, host, or docker (got: $CHECK_TRANSPORT)"
      ;;
  esac
}

verify_caddy_token_env() {
  if [ "$CHECK_CADDY_ENV" = "0" ]; then
    log "CHECK_CADDY_ENV=0; skipping Caddy container token check."
    return 0
  fi
  if ! docker ps --format '{{.Names}}' | grep -qx "$CADDY_CONTAINER"; then
    if [ "$CHECK_CADDY_ENV" = "1" ]; then
      die "Caddy container ${CADDY_CONTAINER} is not running (CHECK_CADDY_ENV=1)."
    fi
    log "NOTE: Caddy container ${CADDY_CONTAINER} not running; skipping Caddy token env check."
    return 0
  fi

  # Compare SHA-256 hash inside Caddy container without printing the token itself.
  local expected_hash caddy_hash
  expected_hash="$(printf '%s' "$API_TOKEN" | sha256sum | awk '{print $1}')"
  if ! caddy_hash="$(docker exec "$CADDY_CONTAINER" sh -c '
    if [ -z "${PUSHKAR_API_TOKEN:-}" ]; then
      echo "MISSING"
    elif [ "${#PUSHKAR_API_TOKEN}" -lt 32 ]; then
      echo "SHORT"
    else
      printf "%s" "$PUSHKAR_API_TOKEN" | sha256sum | awk "{print \$1}"
    fi
  ')"; then
    die "Unable to inspect PUSHKAR_API_TOKEN presence in ${CADDY_CONTAINER}."
  fi

  case "$caddy_hash" in
    MISSING)
      die "PUSHKAR_API_TOKEN is missing/empty in ${CADDY_CONTAINER}. Caddy Option A would send an empty X-API-Token header (HTTP 401)."
      ;;
    SHORT)
      die "PUSHKAR_API_TOKEN in ${CADDY_CONTAINER} is shorter than 32 characters."
      ;;
    *)
      if [ "$caddy_hash" != "$expected_hash" ]; then
        die "PUSHKAR_API_TOKEN in ${CADDY_CONTAINER} does not match ${ENV_FILE} (hash mismatch)."
      fi
      ;;
  esac
  log "Verified ${CADDY_CONTAINER} has matching PUSHKAR_API_TOKEN (hash match; secret never printed)"
}

capture_previous_image() {
  if ! docker inspect "$APP_CONTAINER" >/dev/null 2>&1; then
    log "NOTE: No existing container ${APP_CONTAINER} found; nothing to tag for image rollback."
    return 0
  fi
  PREV_IMAGE_ID="$(docker inspect --format '{{.Image}}' "$APP_CONTAINER")"
  PREV_IMAGE_REF="$(docker inspect --format '{{.Config.Image}}' "$APP_CONTAINER")"

  # Capture exact Git SHA associated with the running image before rebuild
  if [ -n "$PREV_GIT_SHA" ]; then
    PREV_IMAGE_GIT_SHA="$PREV_GIT_SHA"
  elif [ -d "${DEPLOY_DIR}/.git" ] && command -v git >/dev/null 2>&1; then
    PREV_IMAGE_GIT_SHA="$(git -C "$DEPLOY_DIR" -c safe.directory="$DEPLOY_DIR" rev-parse HEAD 2>/dev/null || true)"
  else
    PREV_IMAGE_GIT_SHA=""
  fi

  # Determine a guaranteed taggable target ref (never pass sha256:... or repo@sha256:... to docker tag)
  if is_taggable_image_ref "$PREV_IMAGE_REF"; then
    ROLLBACK_TARGET_REF="$PREV_IMAGE_REF"
  else
    local compose_img
    compose_img="$(resolve_compose_service_image)"
    if [ -n "$compose_img" ]; then
      if is_taggable_image_ref "$compose_img"; then
        ROLLBACK_TARGET_REF="$compose_img"
        log "NOTE: Running container uses non-taggable ref '${PREV_IMAGE_REF}'; using compose service image '${ROLLBACK_TARGET_REF}' for rollback re-tagging."
      else
        die "Running container uses non-taggable ref '${PREV_IMAGE_REF}' AND compose service '${APP_SERVICE}' image '${compose_img}' is digest-pinned/non-taggable. Refusing to deploy without a safe image rollback target."
      fi
    else
      ROLLBACK_TARGET_REF="${COMPOSE_PROJECT}-${APP_SERVICE}:latest"
      log "NOTE: Running container uses non-taggable ref '${PREV_IMAGE_REF}'; using default compose tag '${ROLLBACK_TARGET_REF}' for rollback re-tagging."
    fi
  fi

  local stamp base_repo
  stamp="$(date -u +%Y%m%dT%H%M%SZ)"
  # Strip digest, then strip :tag only if no '/' follows the last ':' (preserves registry:port/repo)
  base_repo="${ROLLBACK_TARGET_REF%@*}"
  if [[ "$base_repo" == *:* ]] && [[ "${base_repo##*:}" != */* ]]; then
    base_repo="${base_repo%:*}"
  fi
  if [ -z "$base_repo" ] || [[ "$base_repo" == sha256* ]]; then
    base_repo="${COMPOSE_PROJECT}-${APP_SERVICE}"
  fi
  ROLLBACK_TAG="${base_repo}:rollback-${stamp}"
  docker tag "$PREV_IMAGE_ID" "$ROLLBACK_TAG"
  log "Tagged previous running image ${PREV_IMAGE_ID} -> ${ROLLBACK_TAG} (target ref: ${ROLLBACK_TARGET_REF}, git_sha: ${PREV_IMAGE_GIT_SHA:-unknown})"

  if [ -n "$ROLLBACK_META_FILE" ]; then
    local meta_dir
    meta_dir="$(dirname "$ROLLBACK_META_FILE")"
    if mkdir -p "$meta_dir" 2>/dev/null; then
      cat > "$ROLLBACK_META_FILE" <<EOF
image_id=${PREV_IMAGE_ID}
image_ref=${PREV_IMAGE_REF}
rollback_target_ref=${ROLLBACK_TARGET_REF}
rollback_tag=${ROLLBACK_TAG}
git_sha=${PREV_IMAGE_GIT_SHA}
captured_at=${stamp}
EOF
      chmod 600 "$ROLLBACK_META_FILE"
      log "Saved rollback image metadata -> ${ROLLBACK_META_FILE}"
    else
      log "WARNING: Could not write ${ROLLBACK_META_FILE}; rollback tag ${ROLLBACK_TAG} is still present in Docker."
    fi
  fi
}

load_saved_rollback_image() {
  if [ -z "$PREV_IMAGE_ID" ]; then
    if [ -n "${ROLLBACK_IMAGE_ID:-}" ]; then
      PREV_IMAGE_ID="$ROLLBACK_IMAGE_ID"
      PREV_IMAGE_REF="${ROLLBACK_IMAGE_REF:-${COMPOSE_PROJECT}-${APP_SERVICE}:latest}"
      ROLLBACK_TARGET_REF="${ROLLBACK_TARGET_REF:-$PREV_IMAGE_REF}"
      ROLLBACK_TAG="${ROLLBACK_IMAGE_TAG:-}"
      PREV_IMAGE_GIT_SHA="${PREV_GIT_SHA:-}"
    elif [ -f "$ROLLBACK_META_FILE" ]; then
      local meta_json
      meta_json="$(parse_env_json "$ROLLBACK_META_FILE")"
      PREV_IMAGE_ID="$(get_env_field "$meta_json" "image_id")"
      PREV_IMAGE_REF="$(get_env_field "$meta_json" "image_ref")"
      ROLLBACK_TARGET_REF="$(get_env_field "$meta_json" "rollback_target_ref")"
      ROLLBACK_TAG="$(get_env_field "$meta_json" "rollback_tag")"
      PREV_IMAGE_GIT_SHA="$(get_env_field "$meta_json" "git_sha")"
    else
      return 1
    fi
  fi

  if [ -z "$PREV_IMAGE_ID" ]; then
    return 1
  fi

  # In ROLLBACK_ONLY=1 with ROLLBACK_TARGET_SHA set, require exact Git SHA match
  if [ "$ROLLBACK_ONLY" = "1" ] && [ -n "$ROLLBACK_TARGET_SHA" ]; then
    if [ -z "$PREV_IMAGE_GIT_SHA" ] || [ "$PREV_IMAGE_GIT_SHA" != "$ROLLBACK_TARGET_SHA" ]; then
      log "CRITICAL: Saved image git_sha ('${PREV_IMAGE_GIT_SHA:-missing}') does not match requested ROLLBACK_TARGET_SHA ('${ROLLBACK_TARGET_SHA}'). Refusing mismatched rollback."
      return 1
    fi
  fi

  if [ -z "$ROLLBACK_TARGET_REF" ]; then
    ROLLBACK_TARGET_REF="$PREV_IMAGE_REF"
  fi
  if ! is_taggable_image_ref "$ROLLBACK_TARGET_REF"; then
    local compose_img
    compose_img="$(resolve_compose_service_image)"
    if [ -n "$compose_img" ] && is_taggable_image_ref "$compose_img"; then
      ROLLBACK_TARGET_REF="$compose_img"
    elif [ -z "$compose_img" ]; then
      ROLLBACK_TARGET_REF="${COMPOSE_PROJECT}-${APP_SERVICE}:latest"
    else
      log "CRITICAL: Rollback target ref '${ROLLBACK_TARGET_REF}' (and compose image '${compose_img}') is non-taggable/digest-pinned."
      return 1
    fi
  fi
  return 0
}

verify_runtime_post_checks() {
  local allow_legacy="${1:-0}"
  detect_transport

  local deadline=$(( $(date +%s) + WAIT_SECONDS ))
  local resp="" code="" body=""
  while :; do
    if resp="$(http_probe GET "/api/health" "" 0 2>/dev/null)"; then
      code="$(printf '%s\n' "$resp" | tail -n 1)"
      body="$(printf '%s\n' "$resp" | sed '$d')"
      if [ "$code" = "200" ] || { [ "$allow_legacy" = "1" ] && [ "$code" = "404" ]; }; then
        break
      fi
    fi
    if [ "$(date +%s)" -ge "$deadline" ]; then
      log "ERROR: Endpoint did not respond within ${WAIT_SECONDS}s via transport=${ACTIVE_TRANSPORT}"
      return 1
    fi
    # In auto mode, re-evaluate transport if container just came up
    if [ "$CHECK_TRANSPORT" = "auto" ]; then
      detect_transport
    fi
    sleep 2
  done

  if [ "$allow_legacy" = "1" ] && [ "$code" = "404" ]; then
    # Pre-PR-#5 rollback image (e.g. 21ddbb5): /api/health does not exist.
    local root_resp root_code
    root_resp="$(http_probe GET "/" "" 0 2>/dev/null || true)"
    root_code="$(printf '%s\n' "$root_resp" | tail -n 1)"
    if [ "$root_code" != "200" ]; then
      log "ERROR: Legacy rollback image did not return HTTP 200 on / (got: ${root_code})"
      return 1
    fi
    log "WARNING: Rolled back to legacy pre-PR-#5 image (/api/health returned 404; / returned 200). Keep Caddy basic_auth enabled and LIVE_TRADING_ENABLED=false!"
    return 0
  fi

  # Verify PAPER-only lock on /api/health
  python3 - "$body" <<'PY' || return 1
import json, sys
data = json.loads(sys.argv[1])
assert data.get("status") == "ok", f"bad status: {data}"
assert data.get("mode") == "PAPER", f"bad mode: {data}"
assert data.get("is_live") is False, f"is_live must be False: {data}"
assert data.get("paper_only_lock") is True, f"paper_only_lock must be True: {data}"
PY
  log "Health check OK: PAPER-only lock active"

  # Verify unauthenticated /api/config returns 401
  local unauth_resp unauth_code
  unauth_resp="$(http_probe GET "/api/config" "" 0)" || return 1
  unauth_code="$(printf '%s\n' "$unauth_resp" | tail -n 1)"
  [ "$unauth_code" = "401" ] || { log "ERROR: Expected 401 for unauthenticated /api/config, got ${unauth_code}"; return 1; }
  log "Unauthenticated /api/config returned HTTP 401 (expected)"

  # Verify authenticated /api/config returns 200 (token sent via stdin, never argv)
  local auth_resp auth_code auth_json
  auth_resp="$(http_probe GET "/api/config" "" 1)" || return 1
  auth_code="$(printf '%s\n' "$auth_resp" | tail -n 1)"
  auth_json="$(printf '%s\n' "$auth_resp" | sed '$d')"
  [ "$auth_code" = "200" ] || { log "ERROR: Expected 200 for authenticated /api/config, got ${auth_code}"; return 1; }
  python3 - "$auth_json" <<'PY' || return 1
import json, sys
data = json.loads(sys.argv[1])
assert data.get("live_trading_enabled") is False
assert data.get("paper_only_lock") is True
assert data.get("trading_mode") == "PAPER"
PY
  log "Authenticated /api/config returned HTTP 200 (PAPER-only verified)"

  # Verify LIVE mode switch via API is blocked with HTTP 403
  local live_resp live_code
  live_resp="$(http_probe POST "/api/trading/mode" '{"target_mode":"LIVE","confirmation_phrase":"ENABLE LIVE TRADING"}' 1)" || return 1
  live_code="$(printf '%s\n' "$live_resp" | tail -n 1)"
  [ "$live_code" = "403" ] || { log "ERROR: Expected 403 for LIVE mode switch, got ${live_code}"; return 1; }
  log "LIVE mode switch rejected with HTTP 403 (expected)"

  # Verify Auto-Bot starts OFF and PAPER-only
  local bot_resp bot_code bot_json
  bot_resp="$(http_probe GET "/api/bot/status" "" 1)" || return 1
  bot_code="$(printf '%s\n' "$bot_resp" | tail -n 1)"
  bot_json="$(printf '%s\n' "$bot_resp" | sed '$d')"
  [ "$bot_code" = "200" ] || { log "ERROR: Expected 200 for /api/bot/status, got ${bot_code}"; return 1; }
  python3 - "$bot_json" <<'PY' || return 1
import json, sys
data = json.loads(sys.argv[1])
assert data.get("running") is False, f"bot running: {data}"
assert data.get("config", {}).get("enabled") is False, f"bot enabled: {data}"
assert data.get("config", {}).get("live_mode") is False, f"bot live_mode: {data}"
PY
  log "Auto-Bot verified OFF and PAPER-only"

  # Verify FastAPI docs are disabled (HTTP 404)
  local docs_resp docs_code
  docs_resp="$(http_probe GET "/docs" "" 0)" || return 1
  docs_code="$(printf '%s\n' "$docs_resp" | tail -n 1)"
  [ "$docs_code" = "404" ] || { log "ERROR: Expected 404 for /docs, got ${docs_code}"; return 1; }
  log "FastAPI /docs disabled (HTTP 404)"
}

restore_previous_image() {
  if ! load_saved_rollback_image; then
    log "CRITICAL: No saved previous image metadata available for image rollback."
    return 1
  fi
  local source_ref="$PREV_IMAGE_ID"
  if ! docker image inspect "$source_ref" >/dev/null 2>&1; then
    if [ -n "$ROLLBACK_TAG" ] && docker image inspect "$ROLLBACK_TAG" >/dev/null 2>&1; then
      source_ref="$ROLLBACK_TAG"
    else
      log "CRITICAL: Saved previous image not found in Docker (${PREV_IMAGE_ID} / ${ROLLBACK_TAG})."
      return 1
    fi
  fi

  log "Restoring previous Docker image ${source_ref} -> ${ROLLBACK_TARGET_REF} (no rebuild, --no-deps)"
  docker tag "$source_ref" "$ROLLBACK_TARGET_REF"
  docker compose -p "$COMPOSE_PROJECT" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" \
    up -d --no-build --no-deps --force-recreate "$APP_SERVICE"

  if [ "$SKIP_POST_CHECKS" = "1" ]; then
    log "SKIP_POST_CHECKS=1; skipped post-rollback HTTP verification."
    return 0
  fi

  local effective_target_sha="${ROLLBACK_TARGET_SHA:-$PREV_IMAGE_GIT_SHA}"
  local allow_legacy=0
  if [ "$ALLOW_LEGACY_ROLLBACK" = "1" ] && is_approved_legacy_sha "$effective_target_sha"; then
    allow_legacy=1
    log "WARNING: Legacy /api/health fallback enabled for approved pre-security commit ${effective_target_sha}."
  elif [ "$ALLOW_LEGACY_ROLLBACK" = "1" ]; then
    log "NOTE: ALLOW_LEGACY_ROLLBACK=1 ignored because target SHA '${effective_target_sha:-unknown}' is not the approved pre-security commit (${APPROVED_LEGACY_SHA}). Enforcing full PR #5 security checks."
  fi
  verify_runtime_post_checks "$allow_legacy"
}

on_exit_rollback() {
  local rc=$?
  if [ "$rc" -ne 0 ] && [ "$DEPLOY_MUTATED" = "1" ] && [ "$IN_ROLLBACK" = "0" ]; then
    IN_ROLLBACK=1
    if [ -z "$PREV_IMAGE_ID" ] && [ -z "${ROLLBACK_IMAGE_ID:-}" ] && [ ! -f "$ROLLBACK_META_FILE" ]; then
      log "Deployment failed (exit ${rc}) on first deploy — no previous image recorded for automatic rollback. Manual inspection required."
      exit 2
    fi
    log "Deployment failed (exit ${rc}) after container replacement — triggering automatic image rollback..."
    if restore_previous_image; then
      log "ROLLED BACK: previous Docker image restored and healthy."
      exit 1
    else
      log "CRITICAL: Automatic image rollback FAILED. Manual intervention required!"
      exit 2
    fi
  fi
  exit "$rc"
}

trap on_exit_rollback EXIT

# 1. Pre-flight safety checks (before touching any container)
[ -f "$COMPOSE_FILE" ] || die "COMPOSE_FILE not found: $COMPOSE_FILE"
[ -f "$ENV_FILE" ] || die "ENV_FILE not found: $ENV_FILE"
[ -r "$ENV_FILE" ] || die "ENV_FILE is not readable: $ENV_FILE"

command -v python3 >/dev/null 2>&1 || die "python3 is required for strict .env parsing and JSON verification"

ENV_JSON="$(parse_env_json "$ENV_FILE")" || die "Strict .env parsing failed for $ENV_FILE"

if has_env_conflict "$ENV_JSON" "LIVE_TRADING_ENABLED"; then
  die "Conflicting duplicate LIVE_TRADING_ENABLED entries found in $ENV_FILE"
fi
if has_env_conflict "$ENV_JSON" "PUSHKAR_API_TOKEN"; then
  die "Conflicting duplicate PUSHKAR_API_TOKEN entries found in $ENV_FILE"
fi

LIVE_FLAG="$(get_env_field "$ENV_JSON" "LIVE_TRADING_ENABLED")"
validate_live_flag "$LIVE_FLAG"

API_TOKEN="$(get_env_field "$ENV_JSON" "PUSHKAR_API_TOKEN")"
if [ -z "$API_TOKEN" ]; then
  die "PUSHKAR_API_TOKEN is missing or empty in $ENV_FILE (protected endpoints would return HTTP 503)."
fi
if [ "${#API_TOKEN}" -lt "$MIN_TOKEN_LEN" ]; then
  die "PUSHKAR_API_TOKEN in $ENV_FILE is shorter than ${MIN_TOKEN_LEN} characters."
fi

HOST_VAL="$(get_env_field "$ENV_JSON" "HOST")"
validate_host_binding "$HOST_VAL"

command -v docker >/dev/null 2>&1 || die "docker is not installed or not on PATH"
command -v curl >/dev/null 2>&1 || die "curl is not installed or not on PATH"

# 2. Validate Docker Compose configuration without mutating state
log "Validating compose configuration: $COMPOSE_FILE (project=$COMPOSE_PROJECT)"
docker compose -p "$COMPOSE_PROJECT" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" config --quiet \
  || die "docker compose config validation failed"

# Ensure APP_SERVICE exists in the compose file
if ! docker compose -p "$COMPOSE_PROJECT" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" config --services | grep -qx "$APP_SERVICE"; then
  die "Service '$APP_SERVICE' not found in $COMPOSE_FILE (override APP_SERVICE if named differently)"
fi

# 3. Handle explicit ROLLBACK_ONLY=1 mode (no rebuild; independent of previous git commit scripts)
if [ "$ROLLBACK_ONLY" = "1" ]; then
  log "ROLLBACK_ONLY=1: restoring previous known-good Docker image..."
  if restore_previous_image; then
    log "ROLLBACK OK: previous image restored and verified."
    exit 0
  else
    log "CRITICAL: ROLLBACK FAILED."
    exit 2
  fi
fi

# 4. Verify Caddy container has matching PUSHKAR_API_TOKEN (Option A) without printing it
verify_caddy_token_env

# 5. Capture & tag currently running Docker image BEFORE building
capture_previous_image

# 6. Build and recreate ONLY the app service (never restarts caddy or other stacks)
log "Building and restarting service '$APP_SERVICE' (--no-deps) in project '$COMPOSE_PROJECT'"
DEPLOY_MUTATED=1
docker compose -p "$COMPOSE_PROJECT" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" \
  up -d --build --no-deps "$APP_SERVICE"

# 7. Run post-deploy checks (triggers automatic image rollback on failure)
if [ "$SKIP_POST_CHECKS" = "1" ]; then
  log "WARNING: SKIP_POST_CHECKS=1 set; skipping runtime HTTP smoke checks."
  DEPLOY_MUTATED=0
  exit 0
fi

verify_runtime_post_checks 0
DEPLOY_MUTATED=0
log "DEPLOY OK: ${APP_CONTAINER} healthy and passed all Phase 4 safety checks"
