# Deployment Runbook — Pushkar Arbitrage Suite (Phase 4, Preparation Only)

> **Status:** Preparation only. Do **not** execute against production until operator sign-off.  
> **Mode:** Strict **PAPER-only lock** (`HARD_PAPER_ONLY = True`), **Auto-Bot OFF**.  
> **Baseline merged commit:** `439638b4fa8edd5fd7f26d10013bb0bb9093cad8` (PR #5).  
> **Previous `main` commit:** `21ddbb5` (see [`docs/ROLLBACK.md`](ROLLBACK.md) security warning before ever rolling back to it).

## Production Topology

| Setting | Value |
| --- | --- |
| VPS Host | `srv2268139` |
| Deployment Directory | `/docker/cryptoarb2` |
| Compose File | `/docker/cryptoarb2/docker-compose.yml` |
| Compose Project | `cryptoarb2` |
| App Container | `cryptoarb2-app-1` |
| Caddy Container | `cryptoarb2-caddy-1` |
| App Port | `8888` (container binds `0.0.0.0:8888`; host port MUST be `127.0.0.1:8888:8888` or unpublished) |
| Data Volume | `cryptoarb2_app_data` |
| Environment File | `/docker/cryptoarb2/.env` (`chmod 600`) |
| Backup Directory | `/docker/backups/cryptoarb2` (`chmod 700`) |
| Caddy Auth Pattern | **Option A** — Caddy `basic_auth` + `header_up X-API-Token {$PUSHKAR_API_TOKEN}` scoped to `/api/*` |

---

## 1. Read-Only Pre-Deploy Discovery (On `srv2268139`)

Run read-only checks first to confirm the live layout matches expectations:

```bash
cd /docker/cryptoarb2
ls -la
git status --short && git rev-parse HEAD
docker ps --filter "name=cryptoarb2"
docker volume inspect cryptoarb2_app_data >/dev/null && echo "Volume OK"
docker inspect cryptoarb2-app-1 --format '{{json .NetworkSettings.Ports}}'
docker inspect cryptoarb2-app-1 --format '{{json .NetworkSettings.Networks}}'
docker inspect cryptoarb2-caddy-1 --format '{{json .NetworkSettings.Networks}}'
docker network inspect "$(docker inspect cryptoarb2-app-1 --format '{{range $k, $v := .NetworkSettings.Networks}}{{$k}}{{end}}')"
docker compose -p cryptoarb2 -f /docker/cryptoarb2/docker-compose.yml config --services
```

Confirm:
1. Whether `/docker/cryptoarb2` is a clean git clone (required by `akp_remote_deploy.sh`).
2. The exact app service name (defaults to `app` in `deploy_vps.sh`; override `APP_SERVICE=...` if different).
3. **Docker networking (P4-03):**
   - `cryptoarb2-app-1` and `cryptoarb2-caddy-1` share a user-defined Docker network so Caddy can reach `http://cryptoarb2-app-1:8888`.
   - Host port `8888` is either bound to `127.0.0.1:8888:8888` (never `0.0.0.0:8888`) or omitted entirely (internal-only).
   - For internal-only stacks where host port `8888` is not published, use `CHECK_TRANSPORT=auto` (or `CHECK_TRANSPORT=docker`) and `HEALTH_URL=docker://cryptoarb2-app-1:8888/api/health` when invoking `akp_remote_deploy.sh`.
4. Where `Caddyfile` is mounted inside `cryptoarb2-caddy-1` (default `/etc/caddy/Caddyfile`; override `CADDYFILE_PATH=...` if different).
5. Which existing subdomains share `cryptoarb2-caddy-1` so you can verify them after reload.

---

## 2. Configure Production Environment Variables (Secrets Stay On VPS)

Generate a strong token on the VPS (**never** commit or paste it in chat):

```bash
openssl rand -hex 32
```

Update `/docker/cryptoarb2/.env` (`chmod 600 /docker/cryptoarb2/.env`) and ensure:

```env
LIVE_TRADING_ENABLED=false
PUSHKAR_API_TOKEN=<generated-64-char-hex-token>
CORS_ALLOWED_ORIGINS=https://<your-production-domain>
PUSHKAR_ENABLE_DOCS=false
HOST=0.0.0.0
PORT=8888
```

> **Important (P4-03 — `HOST` binding inside Docker):**  
> Inside the container, `HOST` **must** be explicitly set to `0.0.0.0` so both `cryptoarb2-caddy-1` (`cryptoarb2-app-1:8888`) and Docker port forwarding can reach the server. Setting `HOST=127.0.0.1` — or leaving `HOST` unset (since `server.py` defaults to `127.0.0.1`) — blocks Caddy and host loopback forwarding; `deploy_vps.sh` refuses empty, `127.0.0.1`, `localhost`, and `::1` unless `ALLOW_LOOPBACK_HOST=1`. Restrict external exposure at the **Docker Compose** layer instead:
> ```yaml
> ports:
>   - "127.0.0.1:8888:8888"   # loopback only — OR omit ports: completely for internal-only
> ```

> **Strict `.env` parsing (P4-06):**  
> `deploy_vps.sh` parses `/docker/cryptoarb2/.env` strictly without sourcing it (handles whitespace, `export`, quotes, and inline `# comments`). It rejects unclosed quotes, control characters, conflicting duplicate entries for `LIVE_TRADING_ENABLED` or `PUSHKAR_API_TOKEN`, and **every** `LIVE_TRADING_ENABLED` value outside the allow-list (`""`/unset, `false`, `0`, `no`, `off`). Values like `true`, `on`, `yes`, and `1` are rejected.

For **Option A** (Caddy injects `X-API-Token`), also ensure `cryptoarb2-caddy-1` receives the **exact same** `PUSHKAR_API_TOKEN` value in its container environment (for example via `env_file: .env` or `environment: [PUSHKAR_API_TOKEN]` in `/docker/cryptoarb2/docker-compose.yml`).

---

## 3. Run Mandatory Pre-Deploy Backup

Always run the backup script **before** editing Caddyfile or deploying. **Recommended:** use `BACKUP_STOP_APP=1` for pre-deploy backups (especially when backing up pre-PR-#5 `21ddbb5`) so the app container is briefly quiesced for a cross-file consistent volume snapshot:

```bash
DEPLOY_DIR=/docker/cryptoarb2 \
ENV_FILE=/docker/cryptoarb2/.env \
BACKUP_DIR=/docker/backups/cryptoarb2 \
BACKUP_STOP_APP=1 \
bash deploy/scripts/backup_vps.sh
```

> **Backup consistency note (P4-04):**
> - `BACKUP_STOP_APP=1` (recommended): stops **only** `cryptoarb2-app-1` (never Caddy or unrelated containers), snapshots `cryptoarb2_app_data`, verifies `tar -tzf`, and restarts `cryptoarb2-app-1` immediately—with an `EXIT`/`INT`/`TERM` cleanup trap guaranteeing restart even if backup or verification fails.
> - `BACKUP_STOP_APP=0` (default hot snapshot): zero downtime, safe for single-file reads on PR #5+ (atomic JSON writes), but does **not** guarantee cross-file consistency across multiple JSON state files or protect pre-PR-#5 (`21ddbb5`) non-atomic writes.

Verify the backup directory pointed to by `/docker/backups/cryptoarb2/LATEST`:

```bash
LATEST="$(cat /docker/backups/cryptoarb2/LATEST)"
ls -la "$LATEST"
cat "$LATEST/backup_meta.txt"
(cd "$LATEST" && sha256sum -c SHA256SUMS)
```

Confirm `env.backup` (mode `0600`), `docker-compose.yml.bak`, `app_data.tar.gz`, `container_meta.json` (redacted, no `Env`), `backup_meta.txt` (`quiesced=true` when `BACKUP_STOP_APP=1`), and `SHA256SUMS` are present.

---

## 4. Update Caddyfile (Option A — Additive Only)

1. Use [`deploy/caddy/Caddyfile.option-a.snippet`](../deploy/caddy/Caddyfile.option-a.snippet) as reference — **do not overwrite** your existing Caddyfile or drop other routes/subdomains.
2. Review the explicit `/api/health` policy:
   - Default snippet uses `@protected not path /api/health` so uptime probes reach `/api/health` (public, returns only `status`, `mode`, `is_live`, `paper_only_lock`).
   - Keep `basic_auth` on all other routes (or move `/api/health` inside `basic_auth` if you prefer private health checks).
3. Strip `Authorization` upstream (`header_up -Authorization`) so Basic Auth credentials are never forwarded to the app.
4. Scope `header_up X-API-Token {$PUSHKAR_API_TOKEN}` strictly to `handle /api/*` (not `/static/*` or `/api/health`).
5. **Token check (P4-05):** `caddy validate` does **not** fail when `{$PUSHKAR_API_TOKEN}` is unset (it silently expands to `""`, causing HTTP 401). Set `CHECK_CADDY_ENV=1` in `deploy_vps.sh` to enforce SHA-256 parity between `cryptoarb2-caddy-1` and `/docker/cryptoarb2/.env` without printing the secret.
6. Validate syntax **before** reloading:
   ```bash
   docker exec cryptoarb2-caddy-1 caddy validate --config /etc/caddy/Caddyfile
   ```
7. Reload (zero downtime; do not restart unrelated services):
   ```bash
   docker exec cryptoarb2-caddy-1 caddy reload --config /etc/caddy/Caddyfile
   ```

*(Note: `caddy` CLI is not installed in CI/dev sandboxes; live `caddy validate` must be executed inside `cryptoarb2-caddy-1` on `srv2268139` before reloading.)*

---

## 5. Deploy App Container Only (`--no-deps`)

Before rebuilding, `deploy_vps.sh` automatically captures and tags the running Docker image (`<repo>:rollback-<stamp>`) and saves metadata to `/docker/backups/cryptoarb2/LAST_GOOD_IMAGE`. If the build, startup, or any post-deploy check fails, its `EXIT` trap automatically restores that exact image with `--no-build --no-deps --force-recreate`.

Option 1 — **Manual deploy on `srv2268139`**:

```bash
DEPLOY_DIR=/docker/cryptoarb2 \
COMPOSE_FILE=/docker/cryptoarb2/docker-compose.yml \
COMPOSE_PROJECT=cryptoarb2 \
APP_SERVICE=app \
APP_CONTAINER=cryptoarb2-app-1 \
CADDY_CONTAINER=cryptoarb2-caddy-1 \
ENV_FILE=/docker/cryptoarb2/.env \
BACKUP_DIR=/docker/backups/cryptoarb2 \
CHECK_CADDY_ENV=1 \
CHECK_TRANSPORT=auto \
HEALTH_URL=http://127.0.0.1:8888/api/health \
bash deploy/scripts/deploy_vps.sh
```

*(For explicit rollback to the saved known-good image without rebuilding, run with `ROLLBACK_ONLY=1` — see [`docs/ROLLBACK.md`](ROLLBACK.md).)*

Option 2 — **GitHub Actions `deploy.yml`** (once `production` environment vars/secrets are configured):

| GitHub Variable / Secret | Value |
| --- | --- |
| `VPS_HOST` | `srv2268139` hostname or IP |
| `VPS_USER` | deploy SSH user |
| `DEPLOY_DIR` | `/docker/cryptoarb2` |
| `DEPLOY_SCRIPT` | `deploy/scripts/deploy_vps.sh` |
| `BACKUP_SCRIPT` | `deploy/scripts/backup_vps.sh` |
| `ENV_FILE` | `/docker/cryptoarb2/.env` |
| `HEALTH_URL` | `http://127.0.0.1:8888/api/health` (or `docker://cryptoarb2-app-1:8888/api/health` for internal-only stacks) |
| `VPS_SSH_KEY` (secret) | deploy private key |
| `VPS_KNOWN_HOSTS` (secret) | pinned host key |

> **Important:** Always use `/api/health` (instant, public, returns `mode: "PAPER"` and `paper_only_lock: true`) as `HEALTH_URL`. **Never** use `/api/status` (synchronously probes external exchanges and can stall up to 24s) or `/api/brokers/status` (auth-protected, returns `401`/`503`).

---

## 6. Post-Deploy Verification Checklist

`deploy_vps.sh` automatically checks items 1–6 via `CHECK_TRANSPORT=auto` (host loopback `curl`, falling back to `docker exec -i ... python3` with stdin token if host port `8888` is unpublished):

1. `GET /api/health` → `200`, `mode: "PAPER"`, `is_live: false`, `paper_only_lock: true`.
2. `GET /api/config` (no token) → `401`.
3. `GET /api/config` (with `X-API-Token` via stdin, never argv) → `200`, `live_trading_enabled: false`, `paper_only_lock: true`.
4. `POST /api/trading/mode` (`LIVE` + confirmation phrase) → `403`.
5. `GET /api/bot/status` → `200`, `running: false`, `config.enabled: false`, `config.live_mode: false`.
6. `GET /docs` → `404`.

Manual checks through Caddy:
7. Open `https://<your-production-domain>/` with Basic Auth:
   - Dashboard loads **without** `#apiAuthBanner` (Option A injects `X-API-Token` on `/api/*`).
   - Header shows `PAPER-ONLY LOCK — SIMULATION ONLY`, LIVE toggle is **disabled**, and `Auto-Bot: OFF`.
   - Broker pills show real status (`PUBLIC_ONLY` or `CONNECTED` with real latency, or `DISCONNECTED` — never fake hardcoded latency).
   - CSV export downloads cleanly via authenticated `apiFetch` Blob.
8. Verify unauthenticated `curl -i https://<your-production-domain>/api/config` returns `401` (blocked by Caddy `basic_auth`).
9. Verify `cryptoarb2-caddy-1` is not forwarding client `Authorization` headers upstream and static assets do not require `X-API-Token`.
10. Verify all other existing subdomains on `cryptoarb2-caddy-1` continue to respond normally.
11. Verify `cryptoarb2-app-1` port `8888` is NOT reachable from the public internet.
