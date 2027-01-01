# Rollback Procedure — Pushkar Arbitrage Suite (`srv2268139` / `cryptoarb2`)

> [!CAUTION]
> **Critical Security Warning When Rolling Back Past PR #5 (`439638b` → `21ddbb5`):**  
> Commit `21ddbb5` predates Phase 2/2.1/3 security hardening. It lacks FastAPI `X-API-Token` authentication, hard `PAPER_ONLY_LOCK`, disabled `/docs`, explicit CORS allow-listing, newline-injection guards, atomic JSON writes, and frontend XSS escaping.  
> If you roll back to `21ddbb5`:
> 1. **Keep Caddy `basic_auth` strictly enabled** — never expose port `8888` publicly.
> 2. **Confirm `LIVE_TRADING_ENABLED=false`** in `/docker/cryptoarb2/.env`.
> 3. **Confirm Auto-Bot is OFF** after restart.

---

## 1. Automatic Rollback (When Using `akp_remote_deploy.sh`)

`deploy/scripts/akp_remote_deploy.sh` automatically checks out `PREV_SHA` and re-runs `deploy/scripts/deploy_vps.sh` if the deploy script or `HEALTH_URL` (`http://127.0.0.1:8888/api/health`) fails.

- Exit code `0`: deploy succeeded and passed health checks.
- Exit code `1`: deploy failed; previous commit restored and healthy.
- Exit code `2`: **manual intervention required** (rollback itself failed).

---

## 2. Manual Code Rollback

### Option A — GitHub Actions (`rollback.yml`)
Trigger **Rollback production** workflow with `target_ref` set to the exact previous commit SHA (recorded in `$BACKUP_DIR/<stamp>/prev_git_sha.txt`, e.g., `21ddbb5`).

### Option B — Break-Glass Direct Rollback on `srv2268139`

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

*(Note: when rolling back to `21ddbb5`, Phase 2 endpoints such as `/api/health` do not exist — check `GET http://127.0.0.1:8888/api/status` or `GET http://127.0.0.1:8888/` instead, and verify `LIVE_TRADING_ENABLED=false`.)*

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

Recreate the app container (and `cryptoarb2-caddy-1` if `PUSHKAR_API_TOKEN` changed in Option A).

---

## 5. Restore Docker Volume `cryptoarb2_app_data` (Only If Data Is Corrupted)

Do **not** restore the data volume for code-only rollbacks — only if JSON state files were corrupted:

```bash
LATEST="$(cat /docker/backups/cryptoarb2/LATEST)"
(cd "$LATEST" && sha256sum -c SHA256SUMS)

# Stop only the app container while restoring
docker stop cryptoarb2-app-1

# Clear and restore volume contents from verified backup archive
docker run --rm \
  -v cryptoarb2_app_data:/dst \
  -v "${LATEST}:/src:ro" \
  alpine:3.20 \
  sh -c 'rm -rf /dst/* && tar -xzf /src/app_data.tar.gz -C /dst'

docker start cryptoarb2-app-1
```

---

## 6. Post-Rollback Verification

1. App container running: `docker ps --filter "name=cryptoarb2"`.
2. Verify `LIVE_TRADING_ENABLED=false` in `/docker/cryptoarb2/.env` (and `paper_only_lock: true` if on `439638b+`).
3. Verify Auto-Bot is OFF.
4. Verify Caddy `basic_auth` rejects unauthenticated requests (`401`).
5. Verify all pre-existing subdomains on `cryptoarb2-caddy-1` remain healthy.
6. Keep backup directory in `/docker/backups/cryptoarb2` until root cause is resolved.
