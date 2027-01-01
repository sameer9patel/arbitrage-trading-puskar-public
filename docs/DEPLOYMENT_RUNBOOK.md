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
| App Port | `8888` (must NOT be exposed publicly) |
| Data Volume | `cryptoarb2_app_data` |
| Environment File | `/docker/cryptoarb2/.env` (`chmod 600`) |
| Backup Directory | `/docker/backups/cryptoarb2` (`chmod 700`) |
| Caddy Auth Pattern | **Option A** — Caddy `basic_auth` + `header_up X-API-Token {$PUSHKAR_API_TOKEN}` |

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
docker compose -p cryptoarb2 -f /docker/cryptoarb2/docker-compose.yml config --services
```

Confirm:
1. Whether `/docker/cryptoarb2` is a clean git clone (required by `akp_remote_deploy.sh`).
2. The exact app service name (defaults to `app` in `deploy_vps.sh`; override `APP_SERVICE=...` if different).
3. Whether port `8888` is bound to `127.0.0.1:8888` on the host (never `0.0.0.0:8888`). If only exposed on the Docker internal network, `HEALTH_URL` / post-deploy curls must either publish `"127.0.0.1:8888:8888"` or be run from the Docker network.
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
HOST=127.0.0.1
PORT=8888
```

For **Option A** (Caddy injects `X-API-Token`), also ensure `cryptoarb2-caddy-1` receives the **exact same** `PUSHKAR_API_TOKEN` value in its container environment (for example via `env_file: .env` or `environment: [PUSHKAR_API_TOKEN]` in `/docker/cryptoarb2/docker-compose.yml`).

---

## 3. Run Mandatory Pre-Deploy Backup

Always run the backup script **before** editing Caddyfile or deploying:

```bash
DEPLOY_DIR=/docker/cryptoarb2 \
ENV_FILE=/docker/cryptoarb2/.env \
BACKUP_DIR=/docker/backups/cryptoarb2 \
bash deploy/scripts/backup_vps.sh
```

Verify the backup directory pointed to by `/docker/backups/cryptoarb2/LATEST`:

```bash
LATEST="$(cat /docker/backups/cryptoarb2/LATEST)"
ls -la "$LATEST"
(cd "$LATEST" && sha256sum -c SHA256SUMS)
```

Confirm `env.backup` (mode `0600`), `docker-compose.yml.bak`, `app_data.tar.gz`, `container_meta.json` (redacted, no `Env`), and `SHA256SUMS` are present.

---

## 4. Update Caddyfile (Option A — Additive Only)

1. Use [`deploy/caddy/Caddyfile.option-a.snippet`](../deploy/caddy/Caddyfile.option-a.snippet) as reference — **do not overwrite** your existing Caddyfile or drop other routes/subdomains.
2. Keep your existing `basic_auth` block intact.
3. Add `header_up X-API-Token {$PUSHKAR_API_TOKEN}` to the app's `reverse_proxy` block (this also overwrites any client-supplied `X-API-Token`).
4. Validate **before** reloading:
   ```bash
   docker exec cryptoarb2-caddy-1 caddy validate --config /etc/caddy/Caddyfile
   ```
5. Reload (zero downtime; do not restart unrelated services):
   ```bash
   docker exec cryptoarb2-caddy-1 caddy reload --config /etc/caddy/Caddyfile
   ```

---

## 5. Deploy App Container Only (`--no-deps`)

Option 1 — **Manual deploy on `srv2268139`** (after checkout of `439638b`):

```bash
DEPLOY_DIR=/docker/cryptoarb2 \
COMPOSE_FILE=/docker/cryptoarb2/docker-compose.yml \
COMPOSE_PROJECT=cryptoarb2 \
APP_SERVICE=app \
APP_CONTAINER=cryptoarb2-app-1 \
ENV_FILE=/docker/cryptoarb2/.env \
HEALTH_URL=http://127.0.0.1:8888/api/health \
bash deploy/scripts/deploy_vps.sh
```

Option 2 — **GitHub Actions `deploy.yml`** (once `production` environment vars/secrets are configured):

| GitHub Variable / Secret | Value |
| --- | --- |
| `VPS_HOST` | `srv2268139` hostname or IP |
| `VPS_USER` | deploy SSH user |
| `DEPLOY_DIR` | `/docker/cryptoarb2` |
| `DEPLOY_SCRIPT` | `deploy/scripts/deploy_vps.sh` |
| `BACKUP_SCRIPT` | `deploy/scripts/backup_vps.sh` |
| `ENV_FILE` | `/docker/cryptoarb2/.env` |
| `HEALTH_URL` | `http://127.0.0.1:8888/api/health` |
| `VPS_SSH_KEY` (secret) | deploy private key |
| `VPS_KNOWN_HOSTS` (secret) | pinned host key |

> **Important:** Always use `/api/health` (instant, public, returns `mode: "PAPER"` and `paper_only_lock: true`) as `HEALTH_URL`. **Never** use `/api/status` (synchronously probes external exchanges and can stall up to 24s) or `/api/brokers/status` (auth-protected, returns `401`/`503`).

---

## 6. Post-Deploy Verification Checklist

`deploy_vps.sh` automatically checks items 1–6 against `127.0.0.1:8888`:

1. `GET /api/health` → `200`, `mode: "PAPER"`, `is_live: false`, `paper_only_lock: true`.
2. `GET /api/config` (no token) → `401`.
3. `GET /api/config` (with `X-API-Token` via stdin) → `200`, `live_trading_enabled: false`, `paper_only_lock: true`.
4. `POST /api/trading/mode` (`LIVE` + confirmation phrase) → `403`.
5. `GET /api/bot/status` → `200`, `running: false`, `config.enabled: false`, `config.live_mode: false`.
6. `GET /docs` → `404`.

Manual checks through Caddy:
7. Open `https://<your-production-domain>/` with Basic Auth:
   - Dashboard loads **without** `#apiAuthBanner` (Option A injects `X-API-Token`).
   - Header shows `PAPER-ONLY LOCK — SIMULATION ONLY`, LIVE toggle is **disabled**, and `Auto-Bot: OFF`.
   - Broker pills show real status (`PUBLIC_ONLY` or `CONNECTED` with real latency, or `DISCONNECTED` — never fake hardcoded latency).
   - CSV export downloads cleanly via authenticated `apiFetch` Blob.
8. Verify unauthenticated `curl -i https://<your-production-domain>/api/config` returns `401` (blocked by Caddy `basic_auth`).
9. Verify all other existing subdomains on `cryptoarb2-caddy-1` continue to respond normally.
10. Verify `cryptoarb2-app-1` port `8888` is NOT reachable from the public internet.
