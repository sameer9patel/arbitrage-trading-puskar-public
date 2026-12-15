#!/usr/bin/env bash
# AKP remote deploy wrapper.
#
# Streamed over SSH stdin by .github/workflows/deploy.yml (ROLLBACK_MODE=0) and
# .github/workflows/rollback.yml (ROLLBACK_MODE=1). It is also safe to run
# directly on the VPS for break-glass operations (docs/ROLLBACK.md §3).
#
# Flow: validate -> backup -> fetch -> detached checkout -> deploy script ->
#       health check -> on failure: checkout previous commit + re-run deploy.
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
#   ENV_FILE         optional path to the production env file, forwarded to scripts
#   HEALTH_URL       URL that must return 2xx after deploy (required)
#   HEALTH_TIMEOUT   seconds to wait for health (default: 90)
#   HEALTH_INTERVAL  seconds between health probes (default: 3)
#   ROLLBACK_MODE    0 = normal deploy with auto-rollback, 1 = manual rollback
#   DEPLOY_PROJECT   state file name under ~/.akp-deploy-state/ (default: dir name)

set -euo pipefail

DEPLOY_DIR="${DEPLOY_DIR:-}"
DEPLOY_REF="${DEPLOY_REF:-}"
DEPLOY_SCRIPT="${DEPLOY_SCRIPT:-deploy/scripts/deploy_vps.sh}"
BACKUP_SCRIPT="${BACKUP_SCRIPT:-}"
ENV_FILE="${ENV_FILE:-}"
HEALTH_URL="${HEALTH_URL:-}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-90}"
HEALTH_INTERVAL="${HEALTH_INTERVAL:-3}"
ROLLBACK_MODE="${ROLLBACK_MODE:-0}"
DEPLOY_PROJECT="${DEPLOY_PROJECT:-$(basename "${DEPLOY_DIR:-project}")}"

STATE_DIR="$HOME/.akp-deploy-state"
STATE_FILE="$STATE_DIR/${DEPLOY_PROJECT}.last"
HISTORY_FILE="$STATE_DIR/${DEPLOY_PROJECT}.history"

log() { printf '[akp-deploy %s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() { log "ERROR: $*"; exit "${2:-1}"; }
g() { git -C "$DEPLOY_DIR" -c safe.directory="$DEPLOY_DIR" "$@"; }

run_with_env() {
  if [ -n "$ENV_FILE" ]; then
    env ENV_FILE="$ENV_FILE" "$@"
  else
    env -u ENV_FILE "$@"
  fi
}

health_check() {
  local deadline last_err
  deadline=$(( $(date +%s) + HEALTH_TIMEOUT ))
  while :; do
    if curl -fsS --max-time 10 -o /dev/null "$HEALTH_URL" 2>/dev/null; then
      return 0
    fi
    if [ "$(date +%s)" -ge "$deadline" ]; then
      log "Health check did not pass within ${HEALTH_TIMEOUT}s: $HEALTH_URL"
      return 1
    fi
    sleep "$HEALTH_INTERVAL"
  done
}

run_deploy_script() {
  [ -f "$DEPLOY_DIR/$DEPLOY_SCRIPT" ] || die "DEPLOY_SCRIPT not found: $DEPLOY_DIR/$DEPLOY_SCRIPT"
  (cd "$DEPLOY_DIR" && run_with_env bash "$DEPLOY_SCRIPT")
}

# ---------------------------------------------------------------------------
# 1. Validate inputs (no changes yet)
# ---------------------------------------------------------------------------
[ -n "$DEPLOY_DIR" ] || die "DEPLOY_DIR is required"
[ -d "$DEPLOY_DIR" ] || die "DEPLOY_DIR does not exist on this host: $DEPLOY_DIR"
[ -n "$DEPLOY_REF" ] || die "DEPLOY_REF is required"
[ -n "$HEALTH_URL" ] || die "HEALTH_URL is required"
command -v git >/dev/null 2>&1 || die "git is not installed on this host"
command -v curl >/dev/null 2>&1 || die "curl is not installed on this host (needed for health checks)"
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

# 6. Run the project deploy script
log "Running deploy script: $DEPLOY_SCRIPT"
set +e
run_deploy_script
deploy_rc=$?
set -e

if [ "$deploy_rc" -eq 0 ] && health_check; then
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

log "Automatic rollback: checking out previous commit $PREV_SHA and re-running $DEPLOY_SCRIPT"
if ! g checkout --detach "$PREV_SHA"; then
  die "ROLLBACK FAILED: could not check out previous commit $PREV_SHA" 2
fi

set +e
run_deploy_script
rollback_rc=$?
set -e

if [ "$rollback_rc" -ne 0 ]; then
  die "ROLLBACK FAILED: deploy script exited with code $rollback_rc on previous commit $PREV_SHA" 2
fi
if ! health_check; then
  die "ROLLBACK FAILED: health check still failing after restoring $PREV_SHA" 2
fi

printf '%s rollback-ok restored=%s failed=%s ref=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$PREV_SHA" "$TARGET_SHA" "$DEPLOY_REF" >> "$HISTORY_FILE"
log "ROLLED BACK: production restored to $PREV_SHA and is healthy."
log "DEPLOY FAILED (sha=$TARGET_SHA was not released). Fix forward on a branch and deploy again."
exit 1
