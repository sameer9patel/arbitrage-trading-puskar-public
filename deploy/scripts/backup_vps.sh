#!/usr/bin/env bash
# Pre-deploy backup script for Pushkar Arbitrage Suite (Docker stack on srv2268139).
# Preparation-only: does NOT modify compose files, .env, images, or Caddy.
#
# Creates a timestamped, mode-0700 backup under BACKUP_DIR containing:
#   - env.backup              (mode 0600 copy of ENV_FILE)
#   - docker-compose.yml.bak  (copy of COMPOSE_FILE)
#   - Caddyfile.bak           (optional snapshot from CADDY_CONTAINER if present)
#   - app_data.tar.gz         (read-only snapshot of Docker volume DATA_VOLUME)
#   - prev_git_sha.txt        (currently checked-out commit, if git repo)
#   - container_meta.json     (redacted container inspect: no Env secret values)
#   - backup_meta.txt         (timestamp, volume, quiesced flag)
#   - SHA256SUMS              (integrity checksums for backup verification)
#
# Consistency note (P4-04):
#   - Default BACKUP_STOP_APP=0 performs a hot snapshot (zero downtime), which
#     protects single-file reads on PR #5+ (atomic JSON writes) but does NOT
#     guarantee cross-file consistency across portfolio/ledger/journal/risk JSONs
#     or protect pre-PR-#5 (21ddbb5) non-atomic writes from partial reads.
#   - Set BACKUP_STOP_APP=1 for pre-deploy backups to briefly quiesce ONLY
#     APP_CONTAINER (never Caddy or other services). A cleanup trap guarantees
#     APP_CONTAINER is restarted even if tar, verification, or checksums fail.

#   - Timeout bounds (validated before any backup directory or Docker call):
#       STOP_TIMEOUT_SEC    default 20,  allowed 1..300 seconds
#       STOP_SETTLE_WAIT    default STOP_TIMEOUT_SEC + 5, allowed 1..600 seconds
#       STOP_RECOVERY_WAIT  default 5,   allowed 1..300 seconds

set -euo pipefail
umask 077

DEPLOY_DIR="${DEPLOY_DIR:-/docker/cryptoarb2}"
COMPOSE_FILE="${COMPOSE_FILE:-${DEPLOY_DIR}/docker-compose.yml}"
ENV_FILE="${ENV_FILE:-${DEPLOY_DIR}/.env}"
BACKUP_DIR="${BACKUP_DIR:-/docker/backups/cryptoarb2}"
APP_CONTAINER="${APP_CONTAINER:-cryptoarb2-app-1}"
CADDY_CONTAINER="${CADDY_CONTAINER:-cryptoarb2-caddy-1}"
CADDYFILE_PATH="${CADDYFILE_PATH:-/etc/caddy/Caddyfile}"
DATA_VOLUME="${DATA_VOLUME:-cryptoarb2_app_data}"
ALPINE_IMAGE="${ALPINE_IMAGE:-alpine:3.20}"
BACKUP_STOP_APP="${BACKUP_STOP_APP:-0}"

MAX_STOP_TIMEOUT_SEC=300
MAX_STOP_SETTLE_WAIT=600
MAX_STOP_RECOVERY_WAIT=300

STOP_TIMEOUT_SEC="${STOP_TIMEOUT_SEC-20}"
STOP_RECOVERY_WAIT="${STOP_RECOVERY_WAIT-5}"

APP_STOPPED_BY_BACKUP=0
QUIESCED="false"
SNAPSHOT_CONTAINER_NAME="cryptoarb2-backup-$$-$(date -u +%s)"
SNAPSHOT_PID=""
SNAPSHOT_STARTED=0
STOP_IN_PROGRESS=0
STOP_PID=""
TRAP_ACTIVE=0

log() { printf '[backup-vps %s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() { log "ERROR: $*"; exit 1; }

terminate_and_reap_pid() {
  local pid="$1" grace_end
  [ -n "$pid" ] || return 0
  if kill -0 "$pid" >/dev/null 2>&1; then
    kill -TERM "$pid" >/dev/null 2>&1 || true
    grace_end=$(( $(date +%s) + 2 ))
    while kill -0 "$pid" >/dev/null 2>&1 && [ "$(date +%s)" -lt "$grace_end" ]; do
      sleep 0.1
    done
    if kill -0 "$pid" >/dev/null 2>&1; then
      kill -KILL "$pid" >/dev/null 2>&1 || true
    fi
  fi
  wait "$pid" >/dev/null 2>&1 || true
}

stop_snapshot_helper() {
  if [ -n "$SNAPSHOT_PID" ]; then
    terminate_and_reap_pid "$SNAPSHOT_PID"
    SNAPSHOT_PID=""
  fi
  if [ "$SNAPSHOT_STARTED" = "1" ] && [ -n "$SNAPSHOT_CONTAINER_NAME" ] && command -v docker >/dev/null 2>&1; then
    docker rm -f "$SNAPSHOT_CONTAINER_NAME" >/dev/null 2>&1 || true
    SNAPSHOT_STARTED=0
  fi
}

# Return codes:
#   0  docker stop settled cleanly; caller should restart APP_CONTAINER and preserve original rc
#   2  docker stop CLI hung and was terminated/reaped, AND APP_CONTAINER is confirmed stopped;
#      caller should perform verified restart while exiting 2 so operator inspects timeout
#   1  stop state remains unsettled/ambiguous; caller must NOT race docker start and must exit 2
wait_for_stop_to_settle() {
  local stop_rc=0 stop_timed_out=0 stop_deadline settle_deadline recovery_deadline state
  stop_deadline=$(( $(date +%s) + STOP_TIMEOUT_SEC + 5 ))

  if [ -n "$STOP_PID" ]; then
    log "Waiting for in-flight docker stop (pid=${STOP_PID}) to finish before restarting ${APP_CONTAINER}..."
    while kill -0 "$STOP_PID" >/dev/null 2>&1; do
      if [ "$(date +%s)" -ge "$stop_deadline" ]; then
        log "CRITICAL: In-flight docker stop (pid=${STOP_PID}) timed out after $((STOP_TIMEOUT_SEC + 5))s — terminating and reaping hung CLI process..."
        terminate_and_reap_pid "$STOP_PID"
        STOP_PID=""
        stop_timed_out=1
        stop_rc=124
        break
      fi
      sleep 0.25
    done
    if [ "$stop_timed_out" = "0" ]; then
      if wait "$STOP_PID" >/dev/null 2>&1; then
        stop_rc=0
      else
        stop_rc=$?
      fi
      STOP_PID=""
    fi
  fi

  state="$(docker inspect --format '{{.State.Status}}' "$APP_CONTAINER" 2>/dev/null || printf 'unknown')"

  # After a hung STOP_PID was terminated/reaped, give any completing daemon stop
  # a bounded recovery window to reach a terminal stopped state before restarting.
  if [ "$stop_timed_out" = "1" ]; then
    if [ "$state" = "stopping" ] && [ "$STOP_RECOVERY_WAIT" -gt 0 ]; then
      log "Hung docker stop CLI terminated with state='${state}'; waiting up to ${STOP_RECOVERY_WAIT}s for daemon stop to finish..."
      recovery_deadline=$(( $(date +%s) + STOP_RECOVERY_WAIT ))
      while [ "$state" = "stopping" ] && [ "$(date +%s)" -lt "$recovery_deadline" ]; do
        sleep 0.25
        state="$(docker inspect --format '{{.State.Status}}' "$APP_CONTAINER" 2>/dev/null || printf 'unknown')"
      done
    fi
    STOP_IN_PROGRESS=0
    case "$state" in
      exited|dead|created)
        log "Container ${APP_CONTAINER} is now '${state}' after terminating hung docker stop — attempting verified recovery restart (will still exit 2)."
        return 2
        ;;
      *)
        log "CRITICAL: Hung docker stop (terminated) did not settle ${APP_CONTAINER} (state='${state}') — refusing to issue racing docker start. Verify ${APP_CONTAINER} manually!"
        return 1
        ;;
    esac
  fi

  # If the docker stop CLI exited cleanly (0), dockerd has finished stopping.
  # If the CLI exited non-zero (e.g. killed mid-flight by process-group SIGINT),
  # 'running' does NOT prove a pending daemon stop is gone — wait up to the full
  # STOP_SETTLE_WAIT window (default STOP_TIMEOUT_SEC + 5) and fail closed on timeout.
  if [ "$stop_rc" -ne 0 ] && { [ "$state" = "running" ] || [ "$state" = "stopping" ]; }; then
    if [ "$STOP_SETTLE_WAIT" -gt 0 ]; then
      log "docker stop exited ${stop_rc} with state='${state}'; waiting up to ${STOP_SETTLE_WAIT}s for pending stop to settle..."
      settle_deadline=$(( $(date +%s) + STOP_SETTLE_WAIT ))
      while { [ "$state" = "running" ] || [ "$state" = "stopping" ]; } && [ "$(date +%s)" -lt "$settle_deadline" ]; do
        sleep 0.25
        state="$(docker inspect --format '{{.State.Status}}' "$APP_CONTAINER" 2>/dev/null || printf 'unknown')"
      done
    fi
  fi

  # Even when stop_rc=0, wait out any lingering 'stopping' transition up to stop_deadline.
  while [ "$state" = "stopping" ] && [ "$(date +%s)" -lt "$stop_deadline" ]; do
    sleep 0.25
    state="$(docker inspect --format '{{.State.Status}}' "$APP_CONTAINER" 2>/dev/null || printf 'unknown')"
  done

  STOP_IN_PROGRESS=0
  if [ "$state" = "stopping" ] || [ "$state" = "unknown" ] || { [ "$stop_rc" -ne 0 ] && [ "$state" = "running" ]; }; then
    log "CRITICAL: Pending docker stop did not settle (stop_rc=${stop_rc}, state='${state}') — refusing to report clean restart. Verify ${APP_CONTAINER} manually!"
    return 1
  fi
  return 0
}

cleanup_restart_app() {
  local rc="${1:-$?}"
  if [ "$TRAP_ACTIVE" = "1" ]; then
    return
  fi
  TRAP_ACTIVE=1
  trap - EXIT INT TERM

  if [ "$STOP_IN_PROGRESS" = "1" ]; then
    local settle_rc=0
    if wait_for_stop_to_settle; then
      settle_rc=0
    else
      settle_rc=$?
    fi
    if [ "$settle_rc" -eq 1 ]; then
      APP_STOPPED_BY_BACKUP=0
      rc=2
    elif [ "$settle_rc" -eq 2 ]; then
      # CLI timed out & was terminated/reaped, container IS stopped: attempt verified restart, exit 2.
      rc=2
    fi
  elif [ "$rc" -ge 128 ]; then
    stop_snapshot_helper
  fi

  if [ "$APP_STOPPED_BY_BACKUP" = "1" ]; then
    log "Cleanup trap (rc=${rc}): restarting ${APP_CONTAINER}..."
    if docker start "$APP_CONTAINER" >/dev/null 2>&1; then
      # Confirm container transitioned back to running state
      local state
      state="$(docker inspect --format '{{.State.Status}}' "$APP_CONTAINER" 2>/dev/null || printf 'unknown')"
      if [ "$state" = "running" ]; then
        log "Restarted ${APP_CONTAINER} (state=running)"
      else
        log "CRITICAL: ${APP_CONTAINER} start returned 0 but state is '${state}' — manual check required!"
        rc=2
      fi
    else
      log "CRITICAL: Failed to restart ${APP_CONTAINER} — manual intervention required!"
      rc=2
    fi
    APP_STOPPED_BY_BACKUP=0
  fi
  exit "$rc"
}

on_sigint() {
  log "Received SIGINT — aborting backup and cleaning up..."
  cleanup_restart_app 130
}

on_sigterm() {
  log "Received SIGTERM — aborting backup and cleaning up..."
  cleanup_restart_app 143
}

trap 'cleanup_restart_app $?' EXIT
trap on_sigint INT
trap on_sigterm TERM

command -v docker >/dev/null 2>&1 || die "docker is not installed or not on PATH"
command -v sha256sum >/dev/null 2>&1 || die "sha256sum is required"
[ -f "$COMPOSE_FILE" ] || die "COMPOSE_FILE not found: $COMPOSE_FILE"
[ -f "$ENV_FILE" ] || die "ENV_FILE not found: $ENV_FILE"

if [ "$BACKUP_STOP_APP" != "0" ] && [ "$BACKUP_STOP_APP" != "1" ]; then
  die "BACKUP_STOP_APP must be 0 or 1 (got: $BACKUP_STOP_APP)"
fi

require_bounded_int() {
  local name="$1" val="$2" max_val="$3"
  if ! [[ "$val" =~ ^[1-9][0-9]*$ ]]; then
    die "${name} must be a positive integer between 1 and ${max_val} (got: '${val}')"
  fi
  # Guard string length before Bash arithmetic to prevent 64-bit integer overflow.
  if [ "${#val}" -gt "${#max_val}" ]; then
    die "${name} must be a positive integer between 1 and ${max_val} (got: '${val}')"
  fi
  if [ "$(( 10#$val ))" -gt "$max_val" ]; then
    die "${name} must be a positive integer between 1 and ${max_val} (got: '${val}')"
  fi
}

require_bounded_int "STOP_TIMEOUT_SEC" "$STOP_TIMEOUT_SEC" "$MAX_STOP_TIMEOUT_SEC"
require_bounded_int "STOP_RECOVERY_WAIT" "$STOP_RECOVERY_WAIT" "$MAX_STOP_RECOVERY_WAIT"
if [ -z "${STOP_SETTLE_WAIT+x}" ]; then
  STOP_SETTLE_WAIT="$(( STOP_TIMEOUT_SEC + 5 ))"
fi
require_bounded_int "STOP_SETTLE_WAIT" "$STOP_SETTLE_WAIT" "$MAX_STOP_SETTLE_WAIT"

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
DEST="${BACKUP_DIR}/${STAMP}"
mkdir -p "$DEST"
chmod 700 "$BACKUP_DIR" "$DEST"

log "Starting backup to $DEST (project dir: $DEPLOY_DIR, quiesce=$BACKUP_STOP_APP)"

# 1. Back up .env (strictly 0600, never printed)
cp -a "$ENV_FILE" "${DEST}/env.backup"
chmod 600 "${DEST}/env.backup"
log "Backed up ENV_FILE -> env.backup (mode 0600)"

# 2. Back up docker-compose.yml
cp -a "$COMPOSE_FILE" "${DEST}/docker-compose.yml.bak"
chmod 600 "${DEST}/docker-compose.yml.bak"
log "Backed up COMPOSE_FILE -> docker-compose.yml.bak"

# 3. Record current git commit SHA if DEPLOY_DIR is a git checkout
if [ -d "${DEPLOY_DIR}/.git" ] && command -v git >/dev/null 2>&1; then
  git -C "$DEPLOY_DIR" -c safe.directory="$DEPLOY_DIR" rev-parse HEAD > "${DEST}/prev_git_sha.txt"
  chmod 600 "${DEST}/prev_git_sha.txt"
  log "Recorded prev_git_sha.txt"
else
  log "NOTE: $DEPLOY_DIR is not a git repo; skipping prev_git_sha.txt"
fi

# 4. Snapshot Caddyfile inside Caddy container (read-only; non-fatal if custom path)
if docker ps --format '{{.Names}}' | grep -qx "$CADDY_CONTAINER"; then
  if docker exec "$CADDY_CONTAINER" sh -c "test -r '${CADDYFILE_PATH}' && cat '${CADDYFILE_PATH}'" > "${DEST}/Caddyfile.bak" 2>/dev/null; then
    chmod 600 "${DEST}/Caddyfile.bak"
    log "Backed up ${CADDY_CONTAINER}:${CADDYFILE_PATH} -> Caddyfile.bak"
  else
    rm -f "${DEST}/Caddyfile.bak"
    log "WARNING: Could not read ${CADDY_CONTAINER}:${CADDYFILE_PATH}; set CADDYFILE_PATH if non-default."
  fi
else
  log "WARNING: Caddy container ${CADDY_CONTAINER} not running; skipping Caddyfile.bak"
fi

# 5. Save redacted container metadata (explicitly excludes Env to avoid leaking secrets)
APP_WAS_RUNNING=0
if docker inspect "$APP_CONTAINER" >/dev/null 2>&1; then
  docker inspect \
    --format '{"Name":{{json .Name}},"Image":{{json .Image}},"ConfigImage":{{json .Config.Image}},"State":{{json .State.Status}},"RestartPolicy":{{json .HostConfig.RestartPolicy}},"Mounts":{{json .Mounts}},"Ports":{{json .NetworkSettings.Ports}},"Labels":{{json .Config.Labels}}}' \
    "$APP_CONTAINER" > "${DEST}/container_meta.json"
  chmod 600 "${DEST}/container_meta.json"
  log "Saved redacted container metadata -> container_meta.json"
  if [ "$(docker inspect --format '{{.State.Running}}' "$APP_CONTAINER" 2>/dev/null || printf 'false')" = "true" ]; then
    APP_WAS_RUNNING=1
  fi
else
  log "NOTE: App container ${APP_CONTAINER} not found; skipping container_meta.json"
fi

# 6. Snapshot Docker data volume read-only (optionally quiesced with guaranteed restart)
docker volume inspect "$DATA_VOLUME" >/dev/null 2>&1 || die "Required Docker volume not found: $DATA_VOLUME"

if [ "$BACKUP_STOP_APP" = "1" ] && [ "$APP_WAS_RUNNING" = "1" ]; then
  log "Quiescing ${APP_CONTAINER} briefly for consistent volume snapshot..."
  # Mark before stopping in case SIGTERM/interrupt occurs mid-stop
  APP_STOPPED_BY_BACKUP=1
  STOP_IN_PROGRESS=1
  docker stop --time "$STOP_TIMEOUT_SEC" "$APP_CONTAINER" >/dev/null &
  STOP_PID=$!
  stop_settle_rc=0
  if wait_for_stop_to_settle; then
    stop_settle_rc=0
  else
    stop_settle_rc=$?
  fi
  if [ "$stop_settle_rc" -eq 1 ]; then
    APP_STOPPED_BY_BACKUP=0
    exit 2
  elif [ "$stop_settle_rc" -eq 2 ]; then
    # Hung CLI was terminated/reaped and container IS stopped:
    # let cleanup trap perform verified recovery restart and exit 2 (skip backup).
    exit 2
  fi
  QUIESCED="true"
  log "${APP_CONTAINER} stopped for consistent backup"
elif [ "$BACKUP_STOP_APP" = "0" ] && [ "$APP_WAS_RUNNING" = "1" ]; then
  log "WARNING: Hot backup mode (BACKUP_STOP_APP=0). Use BACKUP_STOP_APP=1 for cross-file consistency or pre-PR-#5 snapshots."
fi

# Run snapshot in background + wait so SIGINT/SIGTERM interrupts promptly
SNAPSHOT_STARTED=1
docker run --rm --name "$SNAPSHOT_CONTAINER_NAME" \
  -v "${DATA_VOLUME}:/src:ro" \
  -v "${DEST}:/dst" \
  "$ALPINE_IMAGE" \
  tar -czf /dst/app_data.tar.gz -C /src . &
SNAPSHOT_PID=$!
wait "$SNAPSHOT_PID"
SNAPSHOT_PID=""
SNAPSHOT_STARTED=0

chmod 600 "${DEST}/app_data.tar.gz"
tar -tzf "${DEST}/app_data.tar.gz" >/dev/null || die "Backup archive verification failed: app_data.tar.gz"
log "Verified Docker volume snapshot: app_data.tar.gz (quiesced=${QUIESCED})"

# Restart app immediately after snapshot succeeds (before checksums finish);
# trap remains armed as a safety net if anything fails before restart completes.
if [ "$APP_STOPPED_BY_BACKUP" = "1" ]; then
  log "Restarting ${APP_CONTAINER} immediately after volume snapshot..."
  docker start "$APP_CONTAINER" >/dev/null
  state="$(docker inspect --format '{{.State.Status}}' "$APP_CONTAINER" 2>/dev/null || printf 'unknown')"
  [ "$state" = "running" ] || die "${APP_CONTAINER} did not return to running state (got: ${state})"
  APP_STOPPED_BY_BACKUP=0
  log "${APP_CONTAINER} is running again"
fi

# 7. Write backup metadata, checksum manifest, and latest pointer
cat > "${DEST}/backup_meta.txt" <<EOF
timestamp_utc=${STAMP}
deploy_dir=${DEPLOY_DIR}
app_container=${APP_CONTAINER}
data_volume=${DATA_VOLUME}
quiesced=${QUIESCED}
EOF
chmod 600 "${DEST}/backup_meta.txt"

(cd "$DEST" && sha256sum ./* > SHA256SUMS && chmod 600 SHA256SUMS)
printf '%s\n' "$DEST" > "${BACKUP_DIR}/LATEST"
chmod 600 "${BACKUP_DIR}/LATEST"

log "BACKUP OK: $DEST (quiesced=${QUIESCED})"
