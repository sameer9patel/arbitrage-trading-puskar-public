#!/usr/bin/env bash
# Pre-deploy backup script for Pushkar Arbitrage Suite (Docker stack on srv2268139).
# Preparation-only: does NOT modify running containers, volumes, .env, or Caddy.
#
# Creates a timestamped, mode-0700 backup under BACKUP_DIR containing:
#   - env.backup              (mode 0600 copy of ENV_FILE)
#   - docker-compose.yml.bak  (copy of COMPOSE_FILE)
#   - Caddyfile.bak           (optional snapshot from CADDY_CONTAINER if present)
#   - app_data.tar.gz         (read-only snapshot of Docker volume DATA_VOLUME)
#   - prev_git_sha.txt        (currently checked-out commit, if git repo)
#   - container_meta.json     (redacted container inspect: no Env secret values)
#   - SHA256SUMS              (integrity checksums for backup verification)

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

log() { printf '[backup-vps %s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() { log "ERROR: $*"; exit 1; }

command -v docker >/dev/null 2>&1 || die "docker is not installed or not on PATH"
command -v sha256sum >/dev/null 2>&1 || die "sha256sum is required"
[ -f "$COMPOSE_FILE" ] || die "COMPOSE_FILE not found: $COMPOSE_FILE"
[ -f "$ENV_FILE" ] || die "ENV_FILE not found: $ENV_FILE"

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
DEST="${BACKUP_DIR}/${STAMP}"
mkdir -p "$DEST"
chmod 700 "$BACKUP_DIR" "$DEST"

log "Starting backup to $DEST (project dir: $DEPLOY_DIR)"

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
if docker inspect "$APP_CONTAINER" >/dev/null 2>&1; then
  docker inspect \
    --format '{"Name":{{json .Name}},"Image":{{json .Image}},"State":{{json .State.Status}},"RestartPolicy":{{json .HostConfig.RestartPolicy}},"Mounts":{{json .Mounts}},"Ports":{{json .NetworkSettings.Ports}},"Labels":{{json .Config.Labels}}}' \
    "$APP_CONTAINER" > "${DEST}/container_meta.json"
  chmod 600 "${DEST}/container_meta.json"
  log "Saved redacted container metadata -> container_meta.json"
else
  log "NOTE: App container ${APP_CONTAINER} not found; skipping container_meta.json"
fi

# 6. Snapshot Docker data volume read-only and verify archive integrity
if docker volume inspect "$DATA_VOLUME" >/dev/null 2>&1; then
  docker run --rm \
    -v "${DATA_VOLUME}:/src:ro" \
    -v "${DEST}:/dst" \
    "$ALPINE_IMAGE" \
    tar -czf /dst/app_data.tar.gz -C /src .
  chmod 600 "${DEST}/app_data.tar.gz"
  tar -tzf "${DEST}/app_data.tar.gz" >/dev/null || die "Backup archive verification failed: app_data.tar.gz"
  log "Verified Docker volume snapshot: app_data.tar.gz"
else
  die "Required Docker volume not found: $DATA_VOLUME"
fi

# 7. Write checksum manifest and latest pointer
(cd "$DEST" && sha256sum ./* > SHA256SUMS && chmod 600 SHA256SUMS)
printf '%s\n' "$DEST" > "${BACKUP_DIR}/LATEST"
chmod 600 "${BACKUP_DIR}/LATEST"

log "BACKUP OK: $DEST"
