# Rollback Procedure — Pushkar Arbitrage Suite (`srv2268139` / `cryptoarb2`)

> [!CAUTION]
> **Critical Security Warning When Rolling Back Past PR #5 (`439638b` → `21ddbb5`):**  
> Commit `21ddbb5` predates Phase 2/2.1/3 security hardening. It lacks FastAPI `X-API-Token` authentication, hard `PAPER_ONLY_LOCK`, disabled `/docs`, explicit CORS allow-listing, newline-injection guards, atomic JSON writes, and frontend XSS escaping.  
> If you roll back to `21ddbb5`:
> 1. **Keep Caddy `basic_auth` strictly enabled** — never expose port `8888` publicly.
> 2. **Confirm `LIVE_TRADING_ENABLED=false`** in `/docker/cryptoarb2/.env`.
> 3. **Confirm Auto-Bot is OFF** after restart.

---

## 1. Automatic Rollback (Image-Level & Script-Independent)

Both automated and manual deploys capture the exact running Docker image **before** rebuilding:

1. **`deploy_vps.sh` (P4-02):** Tags the previously running container image as `<repo>:rollback-<stamp>` (resolving a taggable ref safely even if `.Config.Image` is `sha256:...` or `repo@sha256:...`) and writes `/docker/backups/cryptoarb2/LAST_GOOD_IMAGE` including `git_sha` and `rollback_target_ref`. If build, startup, or post-deploy verification fails, its `EXIT` trap automatically restores that exact image with `docker compose up -d --no-build --no-deps --force-recreate` (no rebuild required).
2. **`akp_remote_deploy.sh` (P4-01):** Stages a copy of `deploy_vps.sh` outside `/docker/cryptoarb2` (`mktemp`, mode `0700`, removed on `EXIT`) and captures the running image metadata **before** `git checkout`. Even when `PREV_SHA` does not contain `deploy/scripts/deploy_vps.sh` (such as `21ddbb5` or `439638b`), automatic rollback checks out `PREV_SHA` and runs the staged script with `ROLLBACK_ONLY=1` so rollback never fails with `DEPLOY_SCRIPT not found`.

When rolling back to a PR #5+ image (including `439638b`), **all** runtime security checks remain strictly enforced (`paper_only_lock: true`, `401` unauth `/api/config`, `403` LIVE switch, Auto-Bot OFF, `/docs` `404`). Legacy `/api/health` → `404` fallback is permitted **only** when `ALLOW_LEGACY_ROLLBACK=1` AND the rollback target SHA matches the approved pre-security commit `21ddbb591caa206ff57f82bcba7322b63dff8d2b`.

Exit codes for `akp_remote_deploy.sh` and `deploy_vps.sh`:
- `0`: deploy (or explicit `ROLLBACK_ONLY=1` rollback) succeeded and passed checks.
- `1`: deploy failed; previous image/commit restored and healthy.
- `2`: **manual intervention required** (rollback itself failed, `LAST_GOOD_IMAGE` SHA mismatch, digest-pinned non-taggable ref, or first deploy had no prior image).

---

## 2. Manual Rollback

### Option A — Instant Saved-Image Rollback (`ROLLBACK_ONLY=1`, Recommended)

Restores the exact known-good Docker image recorded in `/docker/backups/cryptoarb2/LAST_GOOD_IMAGE` **without rebuilding** (enforcing exact `git_sha` match when `ROLLBACK_TARGET_SHA` is provided):

```bash
DEPLOY_DIR=/docker/cryptoarb2 \
COMPOSE_FILE=/docker/cryptoarb2/docker-compose.yml \
COMPOSE_PROJECT=cryptoarb2 \
APP_SERVICE=app \
APP_CONTAINER=cryptoarb2-app-1 \
ENV_FILE=/docker/cryptoarb2/.env \
BACKUP_DIR=/docker/backups/cryptoarb2 \
CHECK_TRANSPORT=auto \
ROLLBACK_ONLY=1 \
ROLLBACK_TARGET_SHA="<exact-40-char-sha-from-LAST_GOOD_IMAGE>" \
bash deploy/scripts/deploy_vps.sh
```

*(If rolling back git history at the same time, stage `deploy_vps.sh` to a temp path first with `cp deploy/scripts/deploy_vps.sh /tmp/deploy_vps.rollback.sh && chmod 700 /tmp/deploy_vps.rollback.sh`, run `git checkout --detach "$PREV_SHA"`, execute `/tmp/deploy_vps.rollback.sh` with `ROLLBACK_ONLY=1`, and delete `/tmp/deploy_vps.rollback.sh` afterward.)*

### Option B — GitHub Actions (`rollback.yml`)

Trigger **Rollback production** workflow with `target_ref` set to the exact previous commit SHA (recorded in `$BACKUP_DIR/<stamp>/prev_git_sha.txt`, e.g., `439638b` or `21ddbb5`). When `target_ref` lacks `deploy_vps.sh`, `akp_remote_deploy.sh` requires `LAST_GOOD_IMAGE.git_sha == TARGET_SHA` and fails closed (exit `2`) on any mismatch rather than restoring the wrong image.

### Option C — Break-Glass Direct Rollback on `srv2268139` (Rebuild Fallback)

Only use if `LAST_GOOD_IMAGE` / `rollback-<stamp>` image is unavailable or its `git_sha` does not match the desired commit:

```bash
LATEST="$(cat /docker/backups/cryptoarb2/LATEST)"
PREV_SHA="$(cat "${LATEST}/prev_git_sha.txt")"
echo "Rolling back to: ${PREV_SHA}"

cd /docker/cryptoarb2
git status --short
git checkout --detach "$PREV_SHA"

# Restore app container only (do NOT restart unrelated stacks or Caddy unless Caddyfile changed)
docker compose -p cryptoarb2 -f /docker/cryptoarb2/docker-compose.yml --env-file /docker/cryptoarb2/.env \
  up -d --build --no-deps app
```

*(Note: when rolling back to `21ddbb5`, Phase 2 endpoints such as `/api/health` do not exist — verify `GET /` returns `200` and confirm `LIVE_TRADING_ENABLED=false`.)*

---

## 3. Restore Caddyfile (Only If Caddyfile Was Modified)

```bash
LATEST="$(cat /docker/backups/cryptoarb2/LATEST)"
# Inspect diff first before overwriting
docker exec cryptoarb2-caddy-1 cat /etc/caddy/Caddyfile | diff -u - "${LATEST}/Caddyfile.bak" || true

# Copy backup back to your mounted host Caddyfile path (adjust host path if different), validate, then reload:
# cp -a "${LATEST}/Caddyfile.bak" <host-path-to-Caddyfile>
docker exec cryptoarb2-caddy-1 caddy validate --config /etc/caddy/Caddyfile
docker exec cryptoarb2-caddy-1 caddy reload --config /etc/caddy/Caddyfile
```

Verify existing subdomains still respond normally after reload.

---

## 4. Restore `.env` (Only If Environment File Was Modified)

```bash
LATEST="$(cat /docker/backups/cryptoarb2/LATEST)"
cp -a "${LATEST}/env.backup" /docker/cryptoarb2/.env
chmod 600 /docker/cryptoarb2/.env
grep -E '^LIVE_TRADING_ENABLED=' /docker/cryptoarb2/.env || echo "LIVE_TRADING_ENABLED not set (default false)"
```

Recreate the app container with `--no-deps` (and `cryptoarb2-caddy-1` only if `PUSHKAR_API_TOKEN` changed in Option A).

---

## 5. Restore Docker Volume `cryptoarb2_app_data` (Only If Data Is Corrupted)

Do **not** restore the data volume for code-only rollbacks — only if JSON state files were corrupted. Note the `quiesced` field in `${LATEST}/backup_meta.txt` (P4-04): backups taken with `BACKUP_STOP_APP=1` are cross-file consistent.

```bash
LATEST="$(cat /docker/backups/cryptoarb2/LATEST)"
cat "${LATEST}/backup_meta.txt"
(cd "$LATEST" && sha256sum -c SHA256SUMS)

# Stop only the app container while restoring
docker stop cryptoarb2-app-1

# Clear ALL existing contents including hidden dotfiles (P4-06) and restore from verified archive
docker run --rm \
  -v cryptoarb2_app_data:/dst \
  -v "${LATEST}:/src:ro" \
  alpine:3.20 \
  sh -c 'find /dst -mindepth 1 -delete && tar -xzf /src/app_data.tar.gz -C /dst'

docker start cryptoarb2-app-1
docker inspect --format '{{.State.Status}}' cryptoarb2-app-1
```

---

## 6. Post-Rollback Verification

1. App container running: `docker ps --filter "name=cryptoarb2"`.
2. Verify `LIVE_TRADING_ENABLED=false` in `/docker/cryptoarb2/.env` (and `paper_only_lock: true` if on `439638b+`).
3. Verify Auto-Bot is OFF.
4. Verify Caddy `basic_auth` rejects unauthenticated requests (`401`).
5. Verify all pre-existing subdomains on `cryptoarb2-caddy-1` remain healthy.
6. Verify port `8888` is NOT reachable from the public internet.
7. Keep backup directory in `/docker/backups/cryptoarb2` until root cause is resolved.
