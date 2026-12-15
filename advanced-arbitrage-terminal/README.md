# Advanced Arbitrage Terminal (AAT)

A **separate product** built alongside the Pushkar Arbitrage engine. It shares
no code, database, credentials, containers, network, positions or PnL with the
existing app. See `AUDIT.md` for the isolation contract and Phase 1 findings.

**Mode: PAPER only.** Default and hard-coded behaviour in this build is paper
trading with public market data. There is no live order-placement path:
adapters raise if asked to place a live order, and Scenario B (short spot via
borrowing) stays disabled until an exchange's margin/borrow support is
verified per-adapter.

## Architecture
```
advanced-arbitrage-terminal/
  backend/app/
    config.py        PAPER-first settings; optional X-AAT-Token for mutations
    calculations.py  Depth-walked VWAP, Scenario A/B economics, funding sign
                     convention (longs pay when funding > 0), break-even, ROI, score
    exchange_adapters.py  Capability declarations; Binance/Bybit public REST;
                     CoinDCX/Delta declared-only; live placement refuses
    risk.py          Capital/exposure/daily-loss/depth/slippage limits,
                     circuit breaker, kill switch, unhedged-exposure limit
    paper.py         Virtual account, depth-walked simulated fills, fees,
                     slippage buffer, partial fills, funding settlement sim
    oms.py           Two-leg state machine: COMPLETE | UNMATCHED -> controlled
                     hedge -> CLOSED_OUT | ESCALATED; idempotent client IDs
    backtest.py      Replay with fees/slippage/funding; mid vs bidask labelled
    main.py          FastAPI: /health, scanner, paper pairs, portfolio,
                     risk kill-switch, explain (traceable, rule-based), backtest, /ws/scanner
  frontend/          React + TypeScript + Vite + Tailwind, 21-module terminal
                     (Dashboard … Settings), all wired to the AAT API; empty/error
                     states show instead of fake data. Lightweight Charts is a
                     declared dependency for chart views.
  docker-compose.yml Project `advanced-arbitrage-terminal`; containers
                     aat-backend/aat-frontend/aat-postgres/aat-redis;
                     network aat-net; volumes aat-pgdata/aat-redisdata;
                     localhost-bound ports 18101 (API) and 18102 (UI via nginx proxy)
  migrations/001_init.sql   AAT Postgres schema (applied only to the AAT DB)
  infrastructure/CADDY_SNIPPET.md   Additive-only Caddy site block (example)
  scripts/deploy_new_stack.sh / rollback.sh   AAT-project-only, operator-run on VPS
  backend/tests/     Calculations, paper/OMS/risk, backtest, adapter normalisation
```

## Run locally (this PC)
```powershell
# Backend (from repo root; uses the repo venv if you prefer)
python -m pytest advanced-arbitrage-terminal/backend/tests -q
```
```bash
cd advanced-arbitrage-terminal/backend
uvicorn app.main:app --port 18101
# Frontend (requires `npm install` first — see Limitations)
cd ../frontend && npm install && npm run dev   # http://localhost:18102
```
Local backend defaults to SQLite; Docker/VPS uses AAT Postgres + Redis.

## Deploy on the VPS (operator-run, Phase 8 — not yet done)
1. Provide/confirm the Phase 1 VPS facts in `AUDIT.md` (host, IP, free ports
   18101/18102, existing containers, proxy config) — nothing was invented.
2. Copy this directory to `/opt/advanced-arbitrage-terminal/`, create `.env`
   from `.env.example` with a strong `AAT_DB_PASSWORD` (on the VPS only).
3. `scripts/deploy_new_stack.sh` — builds/starts **only** the AAT project.
4. Create DNS A record `advanced-arbitrage` → VPS IP; append the Caddy block
   from `infrastructure/CADDY_SNIPPET.md` (back up the existing file first,
   reload — never overwrite). Verify HTTPS, then verify every pre-existing
   subdomain still works.
5. Rollback: `scripts/rollback.sh` + remove the Caddy block and reload.

## What is verified / not verified
- ✅ Backend unit tests (calculations, paper/OMS partial-leg hedge, duplicate
  protection, risk circuit breaker, backtest, adapter parsing/capabilities).
- ✅ Existing project untouched — all new files live under this directory.
- ❌ Frontend `npm install`/production build — not run yet (dependency
  installation needs operator go-ahead per repo CLAUDE.md §7).
- ❌ Docker build/compose — no Docker on this PC; run in CI/on VPS.
- ❌ VPS deploy, DNS record, TLS certificate — blocked until the operator
  supplies the VPS facts above; the subdomain currently returns NXDOMAIN.

## Remaining limitations (honest list)
- Public REST polling adapters (Binance depth/funding, Bybit top-of-book);
  the WebSocket scanner endpoint exists, but there is no full incremental
  order-book WebSocket sync/reconnect engine yet — stale data surfaces as an
  explicit error row, never as fabricated prices.
- No live trading, no exchange API-key storage, no margin/borrow verification
  (hence no Scenario B), no cross-exchange execution.
- Persistence in v1 is in-memory paper state + a Postgres schema for the
  deployed stack; wiring the SQLAlchemy repositories is the next increment.
- Authentication is a single optional admin token for mutating endpoints
  (set `AAT_ADMIN_TOKEN` on the VPS); full user/role/session management is
  future work. The analysis endpoint is rule-based and fully traceable; it
  cannot authorise trades.
