#!/usr/bin/env bash
# AKP remote deploy wrapper.
#
# Streamed over SSH stdin by .github/workflows/deploy.yml (ROLLBACK_MODE=0) and
# .github/workflows/rollback.yml (ROLLBACK_MODE=1). It is also safe to run
# directly on the VPS for break-glass operations (docs/ROLLBACK.md §2).
#
# Flow: validate -> backup -> fetch -> stage rollback script -> detached checkout ->
#       deploy script -> health check -> on failure: checkout previous commit +
#       run staged/previous deploy script with ROLLBACK_ONLY=1 (no rebuild).
#
# P4-01: Stages deploy_vps.sh outside DEPLOY_DIR (mktemp, mode 0700, EXIT trap)
#        so rolling back to a commit that lacks deploy_vps.sh (e.g. 21ddbb5 or
#        439638b) still succeeds using the saved rollback script + image metadata.
# P4-02: Captures running container image ID/ref before checkout/deploy so
#        automatic and manual rollback can restore the exact previous image.
# P4-06: Supports internal-only Docker networking via CHECK_TRANSPORT=auto|host|docker
#        and HEALTH_URL=docker://<container>:<port><path> without assuming host port
#        8888 is published.
#
# It never reads, edits or prints secrets. ENV_FILE is only passed through to
# the deploy script by path.
#
# Exit codes:
#   0  deploy (or rollback) succeeded and health check passed
#   1  deploy failed; previous release restored (or nothing had changed yet)
#   2  ROLLBACK FAILED / manual intervention required
#
# Config (environment variables):
#   DEPLOY_DIR       git clone on the VPS (required)
#   DEPLOY_REF       branch, tag or commit SHA to deploy (required)
#   DEPLOY_SCRIPT    project deploy script relative to DEPLOY_DIR
#                    (default: deploy/scripts/deploy_vps.sh)
#   BACKUP_SCRIPT    optional backup script relative to DEPLOY_DIR, run before any change
#   BACKUP_DIR       optional backup directory forwarded to scripts
#   ENV_FILE         optional path to the production env file, forwarded to scripts
#   HEALTH_URL       URL that must return 2xx after deploy (required; supports
#                    http(s)://... or docker://<container>:<port>/api/health)
#   HEALTH_TIMEOUT   seconds to wait for health (default: 90)
#   HEALTH_INTERVAL  seconds between health probes (default: 3)
#   CHECK_TRANSPORT  auto | host | docker (default: auto)
#   APP_CONTAINER    app container name for docker probe/image capture
#                    (default: cryptoarb2-app-1)
#   APP_PORT         app container port for fallback docker probe (default: 8888)
#   ROLLBACK_MODE    0 = normal deploy with auto-rollback, 1 = manual rollback
#   DEPLOY_PROJECT   state file name under ~/.akp-deploy-state/ (default: dir name)

set -euo pipefail

DEPLOY_DIR="${DEPLOY_DIR:-}"
DEPLOY_REF="${DEPLOY_REF:-}"
DEPLOY_SCRIPT="${DEPLOY_SCRIPT:-deploy/scripts/deploy_vps.sh}"
BACKUP_SCRIPT="${BACKUP_SCRIPT:-}"
BACKUP_DIR="${BACKUP_DIR:-}"
ENV_FILE="${ENV_FILE:-}"
HEALTH_URL="${HEALTH_URL:-}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-90}"
HEALTH_INTERVAL="${HEALTH_INTERVAL:-3}"
CHECK_TRANSPORT="${CHECK_TRANSPORT:-auto}"
APP_CONTAINER="${APP_CONTAINER:-cryptoarb2-app-1}"
APP_PORT="${APP_PORT:-8888}"
ROLLBACK_MODE="${ROLLBACK_MODE:-0}"
DEPLOY_PROJECT="${DEPLOY_PROJECT:-$(basename "${DEPLOY_DIR:-project}")}"
ROLLBACK_META_FILE="${ROLLBACK_META_FILE:-}"

APPROVED_LEGACY_SHA="21ddbb591caa206ff57f82bcba7322b63dff8d2b"
CHECK_CADDY_ENV="${CHECK_CADDY_ENV:-}"
COMPOSE_FILE="${COMPOSE_FILE:-}"
COMPOSE_PROJECT="${COMPOSE_PROJECT:-}"
APP_SERVICE="${APP_SERVICE:-}"
CADDY_CONTAINER="${CADDY_CONTAINER:-}"
ALLOW_LOOPBACK_HOST="${ALLOW_LOOPBACK_HOST:-}"
ALLOW_LEGACY_ROLLBACK="${ALLOW_LEGACY_ROLLBACK:-0}"
ROLLBACK_TARGET_SHA="${ROLLBACK_TARGET_SHA:-}"

STATE_DIR="$HOME/.akp-deploy-state"
STATE_FILE="$STATE_DIR/${DEPLOY_PROJECT}.last"
HISTORY_FILE="$STATE_DIR/${DEPLOY_PROJECT}.history"

STAGED_DIR=""
STAGED_PREV_SCRIPT=""
STAGED_TARGET_SCRIPT=""
CAPTURED_IMAGE_ID=""
CAPTURED_IMAGE_REF=""

cleanup_staged() {
  if [ -n "$STAGED_DIR" ] && [ -d "$STAGED_DIR" ]; then
    rm -rf "$STAGED_DIR"
  fi
}
trap cleanup_staged EXIT

log() { printf '[akp-deploy %s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() { log "ERROR: $*"; exit "${2:-1}"; }
g() { git -C "$DEPLOY_DIR" -c safe.directory="$DEPLOY_DIR" "$@"; }

is_approved_legacy_sha() {
  local sha
  sha="$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
  [ "$sha" = "$APPROVED_LEGACY_SHA" ]
}

read_saved_rollback_sha() {
  local meta_file="${ROLLBACK_META_FILE:-${BACKUP_DIR:-/docker/backups/cryptoarb2}/LAST_GOOD_IMAGE}"
  [ -f "$meta_file" ] || return 0
  awk -F= '/^[[:space:]]*git_sha[[:space:]]*=/{sub(/^[[:space:]]*[^=]+=[[:space:]]*/, ""); sub(/[[:space:]]*$/, ""); print; found=1} END{if (!found) print ""}' "$meta_file" | tail -n 1
}

run_with_env() {
  local extra_env=()
  if [ -n "$ENV_FILE" ]; then
    extra_env+=("ENV_FILE=$ENV_FILE")
  else
    extra_env+=("-u" "ENV_FILE")
  fi
  [ -n "$BACKUP_DIR" ] && extra_env+=("BACKUP_DIR=$BACKUP_DIR")
  [ -n "$ROLLBACK_META_FILE" ] && extra_env+=("ROLLBACK_META_FILE=$ROLLBACK_META_FILE")
  [ -n "$COMPOSE_FILE" ] && extra_env+=("COMPOSE_FILE=$COMPOSE_FILE")
  [ -n "$COMPOSE_PROJECT" ] && extra_env+=("COMPOSE_PROJECT=$COMPOSE_PROJECT")
  [ -n "$APP_SERVICE" ] && extra_env+=("APP_SERVICE=$APP_SERVICE")
  [ -n "$CADDY_CONTAINER" ] && extra_env+=("CADDY_CONTAINER=$CADDY_CONTAINER")
  [ -n "$CHECK_CADDY_ENV" ] && extra_env+=("CHECK_CADDY_ENV=$CHECK_CADDY_ENV")
  [ -n "$ALLOW_LOOPBACK_HOST" ] && extra_env+=("ALLOW_LOOPBACK_HOST=$ALLOW_LOOPBACK_HOST")
  if [ "$ROLLBACK_MODE" != "1" ]; then
    [ -n "$CAPTURED_IMAGE_ID" ] && extra_env+=("ROLLBACK_IMAGE_ID=$CAPTURED_IMAGE_ID")
    [ -n "$CAPTURED_IMAGE_REF" ] && extra_env+=("ROLLBACK_IMAGE_REF=$CAPTURED_IMAGE_REF")
    [ -n "${PREV_SHA:-}" ] && extra_env+=("PREV_GIT_SHA=$PREV_SHA")
  fi
  [ -n "$ROLLBACK_TARGET_SHA" ] && extra_env+=("ROLLBACK_TARGET_SHA=$ROLLBACK_TARGET_SHA")
  extra_env+=("ALLOW_LEGACY_ROLLBACK=$ALLOW_LEGACY_ROLLBACK")
  [ -n "$CHECK_TRANSPORT" ] && extra_env+=("CHECK_TRANSPORT=$CHECK_TRANSPORT")
  [ -n "$APP_CONTAINER" ] && extra_env+=("APP_CONTAINER=$APP_CONTAINER")
  [ -n "$APP_PORT" ] && extra_env+=("APP_PORT=$APP_PORT")
  [ -n "$HEALTH_URL" ] && extra_env+=("HEALTH_URL=$HEALTH_URL")
  env "${extra_env[@]}" "$@"
}

# Extract path (e.g. /api/health) from a URL
url_path() {
  local url="$1"
  local rest="${url#*://}"
  if [[ "$rest" == */* ]]; then
    printf '/%s' "${rest#*/}"
  else
    printf '/'
  fi
}

is_loopback_http_url() {
  case "$1" in
    http://127.0.0.1:*|http://127.0.0.1/*|http://localhost:*|http://localhost/*|http://\[::1\]:*|http://\[::1\]/*)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

docker_http_code() {
  local container="$1" port="$2" path="$3"
  local url="http://127.0.0.1:${port}${path}"
  docker exec "$container" python3 - "$url" <<'PY' 2>/dev/null
import sys, urllib.error, urllib.request
url = sys.argv[1]
try:
    with urllib.request.urlopen(url, timeout=5) as resp:
        print(resp.status)
except urllib.error.HTTPError as e:
    print(e.code)
except Exception:
    sys.exit(1)
PY
}

probe_health_once() {
  local allow_legacy="${1:-0}"
  local path code target_container target_port
  path="$(url_path "$HEALTH_URL")"

  if [[ "$HEALTH_URL" == docker://* ]]; then
    local rest="${HEALTH_URL#docker://}"
    local hostport="${rest%%/*}"
    if [[ "$hostport" == *:* ]]; then
      target_container="${hostport%:*}"
      target_port="${hostport##*:}"
    else
      target_container="$hostport"
      target_port="$APP_PORT"
    fi
    code="$(docker_http_code "$target_container" "$target_port" "$path" || true)"
    if [[ "$code" =~ ^2[0-9][0-9]$ ]]; then
      return 0
    fi
    if [ "$allow_legacy" = "1" ] && [ "$code" = "404" ]; then
      local root_code
      root_code="$(docker_http_code "$target_container" "$target_port" "/" || true)"
      if [[ "$root_code" =~ ^2[0-9][0-9]$ ]]; then
        log "WARNING: Legacy rollback image returned 404 on ${path} and ${root_code} on / (keep Caddy basic_auth and LIVE_TRADING_ENABLED=false)."
        return 0
      fi
    fi
    return 1
  fi

  if [ "$CHECK_TRANSPORT" != "docker" ]; then
    code="$(curl -sS --max-time 10 -o /dev/null -w '%{http_code}' "$HEALTH_URL" 2>/dev/null || true)"
    if [[ "$code" =~ ^2[0-9][0-9]$ ]]; then
      return 0
    fi
    if [ "$allow_legacy" = "1" ] && [ "$code" = "404" ]; then
      local base_url="${HEALTH_URL%"$path"}/"
      local root_code
      root_code="$(curl -sS --max-time 10 -o /dev/null -w '%{http_code}' "$base_url" 2>/dev/null || true)"
      if [[ "$root_code" =~ ^2[0-9][0-9]$ ]]; then
        log "WARNING: Legacy rollback image returned 404 on ${path} and ${root_code} on / (keep Caddy basic_auth and LIVE_TRADING_ENABLED=false)."
        return 0
      fi
    fi
    if [ "$CHECK_TRANSPORT" = "host" ]; then
      return 1
    fi
  fi

  # Docker internal probe for internal-only stacks (CHECK_TRANSPORT=docker, or
  # CHECK_TRANSPORT=auto when HEALTH_URL targets loopback and host port is unpublished)
  if [ "$CHECK_TRANSPORT" = "docker" ] || { [ "$CHECK_TRANSPORT" = "auto" ] && is_loopback_http_url "$HEALTH_URL"; }; then
    if command -v docker >/dev/null 2>&1 && docker inspect "$APP_CONTAINER" >/dev/null 2>&1; then
      code="$(docker_http_code "$APP_CONTAINER" "$APP_PORT" "$path" || true)"
      if [[ "$code" =~ ^2[0-9][0-9]$ ]]; then
        return 0
      fi
      if [ "$allow_legacy" = "1" ] && [ "$code" = "404" ]; then
        local root_code
        root_code="$(docker_http_code "$APP_CONTAINER" "$APP_PORT" "/" || true)"
        if [[ "$root_code" =~ ^2[0-9][0-9]$ ]]; then
          log "WARNING: Legacy rollback image returned 404 on ${path} and ${root_code} on / via docker exec (keep Caddy basic_auth and LIVE_TRADING_ENABLED=false)."
          return 0
        fi
      fi
    fi
  fi

  return 1
}

health_check() {
  local allow_legacy="${1:-0}"
  local deadline
  deadline=$(( $(date +%s) + HEALTH_TIMEOUT ))
  while :; do
    if probe_health_once "$allow_legacy"; then
      return 0
    fi
    if [ "$(date +%s)" -ge "$deadline" ]; then
      log "Health check did not pass within ${HEALTH_TIMEOUT}s: $HEALTH_URL (transport=$CHECK_TRANSPORT)"
      return 1
    fi
    sleep "$HEALTH_INTERVAL"
  done
}

stage_script() {
  local src="$1" dst_name="$2"
  [ -f "$src" ] || return 1
  if [ -z "$STAGED_DIR" ]; then
    STAGED_DIR="$(mktemp -d)"
    chmod 700 "$STAGED_DIR"
  fi
  local dst="${STAGED_DIR}/${dst_name}"
  cp "$src" "$dst"
  chmod 700 "$dst"
  printf '%s' "$dst"
}

capture_running_image() {
  if ! command -v docker >/dev/null 2>&1; then
    return 0
  fi
  if docker inspect "$APP_CONTAINER" >/dev/null 2>&1; then
    CAPTURED_IMAGE_ID="$(docker inspect --format '{{.Image}}' "$APP_CONTAINER" 2>/dev/null || true)"
    CAPTURED_IMAGE_REF="$(docker inspect --format '{{.Config.Image}}' "$APP_CONTAINER" 2>/dev/null || true)"
    if [ -n "$CAPTURED_IMAGE_ID" ]; then
      log "Captured currently running image for ${APP_CONTAINER}: ${CAPTURED_IMAGE_ID} (${CAPTURED_IMAGE_REF:-unknown})"
    fi
  fi
}

run_deploy_script() {
  local script_path="${1:-$DEPLOY_DIR/$DEPLOY_SCRIPT}"
  local rollback_only="${2:-0}"
  [ -f "$script_path" ] || die "DEPLOY_SCRIPT not found: $script_path"
  if [ "$rollback_only" = "1" ]; then
    (cd "$DEPLOY_DIR" && run_with_env env ROLLBACK_ONLY=1 bash "$script_path")
  else
    (cd "$DEPLOY_DIR" && run_with_env bash "$script_path")
  fi
}

select_rollback_script() {
  # Prefer a script that supports ROLLBACK_ONLY=1 so we restore the exact saved
  # image without rebuilding, even when PREV_SHA predates deploy_vps.sh (P4-01).
  local candidate
  for candidate in "$DEPLOY_DIR/$DEPLOY_SCRIPT" "$STAGED_TARGET_SCRIPT" "$STAGED_PREV_SCRIPT"; do
    if [ -n "$candidate" ] && [ -f "$candidate" ] && grep -q 'ROLLBACK_ONLY' "$candidate"; then
      printf '%s|1' "$candidate"
      return 0
    fi
  done
  for candidate in "$DEPLOY_DIR/$DEPLOY_SCRIPT" "$STAGED_PREV_SCRIPT" "$STAGED_TARGET_SCRIPT"; do
    if [ -n "$candidate" ] && [ -f "$candidate" ]; then
      printf '%s|0' "$candidate"
      return 0
    fi
  done
  return 1
}

# ---------------------------------------------------------------------------
# 1. Validate inputs (no changes yet)
# ---------------------------------------------------------------------------
[ -n "$DEPLOY_DIR" ] || die "DEPLOY_DIR is required"
[ -d "$DEPLOY_DIR" ] || die "DEPLOY_DIR does not exist on this host: $DEPLOY_DIR"
[ -n "$DEPLOY_REF" ] || die "DEPLOY_REF is required"
[ -n "$HEALTH_URL" ] || die "HEALTH_URL is required"
case "$CHECK_TRANSPORT" in
  auto|host|docker) ;;
  *) die "CHECK_TRANSPORT must be auto, host, or docker (got: $CHECK_TRANSPORT)" ;;
esac
command -v git >/dev/null 2>&1 || die "git is not installed on this host"
if [[ "$HEALTH_URL" != docker://* ]] && [ "$CHECK_TRANSPORT" != "docker" ]; then
  command -v curl >/dev/null 2>&1 || die "curl is not installed on this host (needed for health checks)"
fi
g rev-parse --is-inside-work-tree >/dev/null 2>&1 || die "DEPLOY_DIR is not a git clone: $DEPLOY_DIR"
mkdir -p "$STATE_DIR" && chmod 700 "$STATE_DIR"

if [ "$ROLLBACK_MODE" = "1" ]; then
  log "MODE=rollback project=$DEPLOY_PROJECT dir=$DEPLOY_DIR target=$DEPLOY_REF"
else
  log "MODE=deploy project=$DEPLOY_PROJECT dir=$DEPLOY_DIR ref=$DEPLOY_REF"
fi

# 2. Refuse to touch a dirty working tree (protects uncommitted work on the VPS)
if [ -n "$(g status --porcelain)" ]; then
  g status --short >&2 || true
  die "Working tree in $DEPLOY_DIR has local modifications; refusing to continue. Commit, stash or revert them on the VPS first."
fi

PREV_SHA="$(g rev-parse HEAD)"
log "Current checked-out commit (PREV_SHA): $PREV_SHA"

# Stage previous deploy script (if present) and capture running image BEFORE checkout
if [ -f "$DEPLOY_DIR/$DEPLOY_SCRIPT" ]; then
  STAGED_PREV_SCRIPT="$(stage_script "$DEPLOY_DIR/$DEPLOY_SCRIPT" "deploy_prev.sh")"
  log "Staged previous deploy script outside repo for rollback safety"
fi
capture_running_image

# 3. Backup BEFORE any change
if [ -n "$BACKUP_SCRIPT" ]; then
  [ -f "$DEPLOY_DIR/$BACKUP_SCRIPT" ] || die "BACKUP_SCRIPT not found: $DEPLOY_DIR/$BACKUP_SCRIPT"
  log "Running backup script: $BACKUP_SCRIPT"
  if ! (cd "$DEPLOY_DIR" && run_with_env bash "$BACKUP_SCRIPT"); then
    die "Backup failed — aborting before any change was made" 1
  fi
  log "Backup finished"
fi

# 4. Fetch and resolve the target commit
log "Fetching from origin"
g fetch --prune --tags origin || die "git fetch failed"

TARGET_SHA=""
if g rev-parse --verify --quiet "origin/${DEPLOY_REF}^{commit}" >/dev/null 2>&1; then
  TARGET_SHA="$(g rev-parse "origin/${DEPLOY_REF}^{commit}")"
elif g rev-parse --verify --quiet "${DEPLOY_REF}^{commit}" >/dev/null 2>&1; then
  TARGET_SHA="$(g rev-parse "${DEPLOY_REF}^{commit}")"
elif printf '%s' "$DEPLOY_REF" | grep -qE '^[0-9a-fA-F]{7,40}$' && g fetch origin "$DEPLOY_REF" >/dev/null 2>&1; then
  TARGET_SHA="$(g rev-parse "FETCH_HEAD^{commit}")"
fi
[ -n "$TARGET_SHA" ] || die "Cannot resolve DEPLOY_REF '$DEPLOY_REF' to a commit in $DEPLOY_DIR"
log "Resolved $DEPLOY_REF -> $TARGET_SHA"

# 5. Detached checkout (never moves a local branch, never touches main)
log "Checking out $TARGET_SHA (detached)"
if ! g checkout --detach "$TARGET_SHA"; then
  die "git checkout $TARGET_SHA failed — nothing was deployed"
fi

# Stage target deploy script (if present) so rollback works even when PREV_SHA lacks it (P4-01)
if [ -f "$DEPLOY_DIR/$DEPLOY_SCRIPT" ]; then
  STAGED_TARGET_SCRIPT="$(stage_script "$DEPLOY_DIR/$DEPLOY_SCRIPT" "deploy_target.sh")"
fi

# 6. Run the project deploy script (or staged rollback script when rolling back to a pre-script SHA)
deploy_rc=0
target_is_legacy=0
if is_approved_legacy_sha "$TARGET_SHA"; then
  target_is_legacy=1
fi

if [ "$ROLLBACK_MODE" = "1" ] && [ ! -f "$DEPLOY_DIR/$DEPLOY_SCRIPT" ]; then
  saved_sha="$(read_saved_rollback_sha)"
  if [ -z "$saved_sha" ] || [ "$saved_sha" != "$TARGET_SHA" ]; then
    die "ROLLBACK FAILED: LAST_GOOD_IMAGE git_sha ('${saved_sha:-missing}') does not exactly match target SHA '$TARGET_SHA'. Refusing mismatched image rollback — use break-glass rebuild in docs/ROLLBACK.md §2 Option C while keeping Caddy basic_auth and LIVE_TRADING_ENABLED=false." 2
  fi
  if rb_choice="$(select_rollback_script)"; then
    rb_script="${rb_choice%|*}"
    rb_mode="${rb_choice#*|}"
    ROLLBACK_TARGET_SHA="$TARGET_SHA"
    ALLOW_LEGACY_ROLLBACK="$target_is_legacy"
    log "Target $TARGET_SHA lacks $DEPLOY_SCRIPT — verified LAST_GOOD_IMAGE git_sha match; using staged script ($rb_script, ROLLBACK_ONLY=$rb_mode, legacy_ok=$target_is_legacy)"
    set +e
    run_deploy_script "$rb_script" "$rb_mode"
    deploy_rc=$?
    set -e
  else
    die "ROLLBACK FAILED: target $TARGET_SHA lacks $DEPLOY_SCRIPT and no staged rollback script is available." 2
  fi
else
  if [ "$ROLLBACK_MODE" = "1" ]; then
    ROLLBACK_TARGET_SHA="$TARGET_SHA"
    ALLOW_LEGACY_ROLLBACK="$target_is_legacy"
  else
    ROLLBACK_TARGET_SHA=""
    ALLOW_LEGACY_ROLLBACK=0
  fi
  log "Running deploy script: $DEPLOY_SCRIPT"
  set +e
  run_deploy_script "$DEPLOY_DIR/$DEPLOY_SCRIPT" 0
  deploy_rc=$?
  set -e
fi

post_health_legacy=0
if [ "$ROLLBACK_MODE" = "1" ] && [ "$target_is_legacy" = "1" ]; then
  post_health_legacy=1
fi

if [ "$deploy_rc" -eq 0 ] && health_check "$post_health_legacy"; then
  printf '%s %s\n' "$TARGET_SHA" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$STATE_FILE"
  printf '%s deploy ok ref=%s sha=%s prev=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$DEPLOY_REF" "$TARGET_SHA" "$PREV_SHA" >> "$HISTORY_FILE"
  log "DEPLOY OK sha=$TARGET_SHA health=$HEALTH_URL"
  exit 0
fi

if [ "$deploy_rc" -ne 0 ]; then
  log "Deploy script exited with code $deploy_rc"
else
  log "Deploy script succeeded but health check failed"
fi

# 7. Failure handling
if [ "$ROLLBACK_MODE" = "1" ]; then
  die "ROLLBACK FAILED: target $TARGET_SHA did not come up healthy. Manual intervention required on the VPS." 2
fi

if [ -z "$PREV_SHA" ] || [ "$PREV_SHA" = "$TARGET_SHA" ]; then
  die "Deploy failed and there is no different previous commit to roll back to. Manual intervention required." 2
fi

log "Automatic rollback: checking out previous commit $PREV_SHA"
if ! g checkout --detach "$PREV_SHA"; then
  die "ROLLBACK FAILED: could not check out previous commit $PREV_SHA" 2
fi

if ! rb_choice="$(select_rollback_script)"; then
  die "ROLLBACK FAILED: no deploy/rollback script available for previous commit $PREV_SHA" 2
fi
rb_script="${rb_choice%|*}"
rb_mode="${rb_choice#*|}"
prev_is_legacy=0
if is_approved_legacy_sha "$PREV_SHA"; then
  prev_is_legacy=1
fi
ROLLBACK_TARGET_SHA="$PREV_SHA"
ALLOW_LEGACY_ROLLBACK="$prev_is_legacy"
log "Running rollback script: $rb_script (ROLLBACK_ONLY=$rb_mode, target_sha=$PREV_SHA, legacy_ok=$prev_is_legacy)"

set +e
run_deploy_script "$rb_script" "$rb_mode"
rollback_rc=$?
set -e

if [ "$rollback_rc" -ne 0 ]; then
  die "ROLLBACK FAILED: rollback script exited with code $rollback_rc on previous commit $PREV_SHA" 2
fi
if ! health_check "$prev_is_legacy"; then
  die "ROLLBACK FAILED: health check still failing after restoring $PREV_SHA" 2
fi

printf '%s rollback-ok restored=%s failed=%s ref=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$PREV_SHA" "$TARGET_SHA" "$DEPLOY_REF" >> "$HISTORY_FILE"
log "ROLLED BACK: production restored to $PREV_SHA and is healthy."
log "DEPLOY FAILED (sha=$TARGET_SHA was not released). Fix forward on a branch and deploy again."
exit 1
