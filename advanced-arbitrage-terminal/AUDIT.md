# Phase 1 audit — isolation boundaries (2026-12-15)

## Existing project (Pushkar Arbitrage) — observed, not modified
- Entry point `server.py` (FastAPI), backend modules under `backend/`,
  static frontend under `frontend/`, state as **JSON files under `data/`**.
- **No database and no Redis** in the existing app → nothing to share or clash
  with; AAT still gets its own Postgres + Redis per spec.
- Existing exchange credentials live in the root `.env` (Delta/CoinDCX keys).
  AAT never reads, copies or reuses them. AAT ships with **no exchange keys**
  and public-data adapters only.
- Existing tunnel helpers (`cloudflared/`, `run.bat`, `run.ps1`) untouched.

## This workstation
- Python 3.12.10, pytest 9.2.0, Node v26.14.0 / npm 11.21.3 available.
- **Docker is not installed here** → Docker build/compose validation must run
  in CI or on the VPS. Not marked done locally (CLAUDE.md rule 6).
- Git: work done on branch `feature/advanced-arbitrage-terminal`; tree was
  clean before scaffolding.

## DNS (checked from this workstation)
- `akpterminal.tech` resolves (A 147.79.69.78 / 93.127.173.164, plus IPv6).
- `advanced-arbitrage.akpterminal.tech` → **does not exist yet** (NXDOMAIN).
  Creating the A record needs the DNS provider + the VPS public IP.

## VPS — blocked on operator input (do not invent)
`CLAUDE.md` §2 states the production host/user/dir are **not assigned** for
this repo and there is no configured VPS deployment target. Therefore:
- No SSH/deploy was attempted from this session (CLAUDE.md rule 5).
- Before Phase 8 the operator must provide: VPS IP, SSH access route,
  existing container/port inventory (`docker ps`, `ss -lntp`), free ports
  (AAT proposes localhost-bound 18101/18102 — verify free), free disk/RAM,
  and the live reverse-proxy config (file path + backup) to append one
  additive Caddy site block (`infrastructure/CADDY_SNIPPET.md`).

## Isolation contract implemented in this repo
| Concern | Pushkar (existing) | AAT (new) |
|---|---|---|
| Directory | repo root | `advanced-arbitrage-terminal/` → `/opt/advanced-arbitrage-terminal/` on VPS |
| Compose project | (existing, untouched) | `advanced-arbitrage-terminal` |
| Containers | existing | `aat-backend`, `aat-frontend`, `aat-postgres`, `aat-redis` |
| Network / volumes | existing | `aat-net`, `aat-pgdata`, `aat-redisdata` |
| Database | JSON files in `data/` | Postgres DB `aat` (own user/password) |
| Env / credentials | root `.env` | AAT-only `.env` (never committed), no exchange keys in v1 |
| Host ports | existing | `127.0.0.1:18101`, `127.0.0.1:18102` (localhost only) |
| Hostname | existing subdomains | `advanced-arbitrage.akpterminal.tech` (to be created) |
| Trading mode | existing behaviour | PAPER only; live placement code refuses to run |
