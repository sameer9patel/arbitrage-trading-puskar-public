# Advanced Arbitrage Terminal — Ab Tak Ke Kaam Ki Report (Updated)

**Date:** 15 December 2026 (refresh — pehli report `598abd6` ke baad ke saare fixes shaamil)
**Project:** Pushkar Arbitrage Trading Suite (existing) + Advanced Arbitrage Terminal (alag product)
**Branch:** `feature/advanced-arbitrage-terminal` · **PR:** #2 (open, base `main`, **merge nahi hua**)
**Audited base HEAD:** `e659500` — is refresh ke saath ek aur hardening commit (auth gates + pinned deps + ye updated report) isi branch par hai.

---

## 1. Ek line mein summary

Existing Pushkar engine ko **touch kiye bina** ek completely independent doosra trading terminal banaya gaya hai — apna backend, frontend, Docker stack, PostgreSQL database, Redis cache, risk engine, paper OMS aur deployment scripts ke saath. Abhi **PAPER-only** hai (live trading code mein hi band hai). PR #2 final pre-merge audit ho chuka hai; uske 3 MEDIUM findings (production auth gates, reproducible dependencies, documentation) is update mein band kiye gaye hain. VPS deployment abhi baaki hai kyunki VPS ki details available nahi hain.

## 2. Sabse important baat — existing project safe hai

- PR diff vs `main`: 51 files, **sab additions, existing Pushkar files mein zero modifications/deletions**. AAT ke saare files `advanced-arbitrage-terminal/` mein hain; root par sirf naye infra files add hue (.github workflows, CLAUDE.md, .claude/settings.json, deploy script) jo `main` par pehle the hi nahi.
- Existing app ke source code, `.env` credentials, `data/` JSON files, `cloudflared/` helpers mein **koi change nahi** (git diff se verify kiya gaya — `git diff main...HEAD --name-only` mein AAT folder ke bahar sirf upar wale naye files hain).
- Naya terminal existing database/credentials reuse nahi karta. Existing app mein database hai hi nahi (JSON files); AAT ka apna PostgreSQL database `aat` + Redis instance + alag volumes/network/containers hain (compose project `advanced-arbitrage-terminal`).
- Kaam hamesha feature branch par hua; `main` par direct koi commit nahi. AI PR merge nahi karta.

## 3. Phase 1 — Audit (kya check kiya)

- Existing project structure: FastAPI backend (`server.py`, `backend/`), static frontend, JSON state files, koi database nahi.
- DNS: `akpterminal.tech` resolve hota hai; **`advanced-arbitrage.akpterminal.tech` abhi NXDOMAIN** — DNS record ke liye VPS IP chahiye hoga.
- Toolchain: Python 3.12 + Node is PC par available; **Docker is PC par nahi hai** — Docker builds/config CI par verify hote hain. Isi liye live PostgreSQL/Redis end-to-end abhi bhi **unverified** hai (neeche §9 dekho).
- Koi VPS host assigned nahi (`CLAUDE.md`), isliye koi SSH/deploy attempt nahi hua. Detail `AUDIT.md` mein.

## 4. Phase 2–5 — Backend (current architecture)

Folder: `advanced-arbitrage-terminal/backend/app/`

| Module | Kaam |
|---|---|
| `config.py` | Settings — default **PAPER**, `AAT_LIVE_TRADING_ENABLED` default false, `require_paper()` har trade endpoint par; production detection = `AAT_ENV=production` **ya** PostgreSQL URL |
| `calculations.py` | Depth-walked VWAP economics: Scenario A/B, entry fees executable prices par, **exit fees har leg ki apni mid par**, funding perp price par sahi sign ke saath, borrow/financing, break-even spread, ROI, ranking score |
| `exchange_adapters.py` | Binance/Bybit **public** adapters; capabilities explicitly declared; `place_live_order` hamesha raise karta hai; spot borrowing kahin verified nahi → Scenario B har jagah band (scanner + API + OMS teeno gates) |
| `paper.py` | Paper broker: depth-walked fills, **fees fill time par balance se exactly once deduct**, partial fills par filled qty par fee, funding settlements idempotent |
| `oms.py` | Two-leg state machine: partial leg → matched position + residual hedge (over-filled leg par sahi market/side) → `ESCALATED` + `recover_unmatched()`; blind retry kabhi nahi; reconciliation |
| `risk.py` | Server-side limits: capital, trade exposure, **daily-loss circuit breaker** (close par net PnL incl. funding exactly once record hota hai), max positions, depth/slippage/unhedged checks, global kill switch |
| `persistence.py` | **SQLAlchemy repository wired hai** — `aat_paper_accounts/positions/fills/audit_log` + **`aat_funding_settlements`** durable ledger; lifespan mein build, har write path best-effort persist, health mein `persistence_connected` |
| `cache.py` | Redis 5s TTL cache sirf scanner snapshots ke liye; fail-open; health mein `redis_connected` |
| `backtest.py` | Fees/slippage/funding ke saath backtest; JSON kabhi NaN/Inf nahi (profit factor null jab losses zero hon) |
| `main.py` | FastAPI API: health, scanner (+Redis cache), paper pair/close/funding/recover, portfolio, kill switch, explain, backtest, `/ws/scanner` (scan `asyncio.to_thread` par) |

### Funding settlement rule (current, important)

`POST /api/paper/positions/{id}/funding` par **`settlement_id` mandatory hai** — exchange ka apna settlement timestamp/unique ID (missing/empty → **422**). Server rate/price se koi ID **nahi** banata (pehle `auto:{rate}:{price}` fallback tha, jo genuine duplicate-rate settlement reject kar deta tha — hata diya gaya). Dedup key = `(position_id, settlement_id)`; in-memory set **plus** durable `aat_funding_settlements` table dono check hote hain, isliye restart ke baad bhi duplicate credit nahi hota. Duplicate → `duplicate: true`, 0.0 credit, balance/cumulative funding unchanged.

## 5. Phase 6 — Frontend terminal

Folder: `advanced-arbitrage-terminal/frontend/` (React 18 + TypeScript + Vite 7 + Tailwind, nginx container `/api`+`/ws` ko backend par proxy karta hai).

- **21 modules:** Dashboard, Market Overview, Live Arbitrage Scanner, Spot-Futures Arbitrage, Funding Arbitrage, Combined Arbitrage, Trading Terminal, OMS, Portfolio, Positions, Strategy Builder, Backtesting, Paper Trading, Risk Management, Analytics, AI Trading Assistant, Notifications, Exchange Management, API Management, System Health, Settings.
- Har module backend API se connected; data na mile to error/empty state — **koi fake statistics nahi**.
- Frontend operator token localStorage (`aat_admin_token`) se har REST call par `X-AAT-Token` bhejta hai — isiliye production auth gates (§7) UI ko nahi todte. Exchange secrets browser mein kabhi nahi jaate.
- Known nit: Trading Terminal aur AI Assistant views ek shared `explanation` state use karte hain (output bleed) — fix pending hai, is update ke scope mein nahi tha.

## 6. Infrastructure — alag Docker stack (ready, deploy pending)

- `docker-compose.yml`: project `advanced-arbitrage-terminal`, containers `aat-backend/aat-frontend/aat-postgres/aat-redis`, network `aat-net`, volumes `aat-pgdata/aat-redisdata`, host ports sirf localhost `18101/18102`. Backend env compose mein hi `AAT_TRADING_MODE=PAPER` + `AAT_LIVE_TRADING_ENABLED=false` force karta hai (env override se live on nahi ho sakta is build mein).
- PostgreSQL 16 + Redis 7 isi stack mein hain; schema `migrations/001_init.sql` (database `aat`, funding ledger table shaamil).
- Caddy: `infrastructure/CADDY_SNIPPET.md` — additive-only site block (existing Caddyfile overwrite nahi; backup + validate pehle).
- Deploy/rollback: `scripts/deploy_new_stack.sh` (port collision check, token/placeholder-password refuse, sirf AAT project) aur `scripts/rollback.sh` (sirf AAT down, volumes preserved).
- `.env.example` sirf AAT variables document karta hai; **asli `.env` kabhi commit nahi hua** (secret-guard CI + diff check).

## 7. Security posture (current)

- **Mutating endpoints:** `X-AAT-Token` required jab configured ho (constant-time compare); production mein token configured na ho to **fail-closed 503** (`AAT_ENV=production` ya PostgreSQL URL = production).
- **Read endpoints (is update mein band):** `GET /api/paper/portfolio` par bhi wahi gate hai — production mein bina valid token ke 401/503. Local development (token unset + non-production) mein bina token ke kaam karta hai, jaise pehle tha.
- **WebSocket `/ws/scanner`:** wahi gate handshake se pehle — token `X-AAT-Token` header (non-browser) ya `Sec-WebSocket-Protocol` first value (browser) se; reject = close 4401 (bad/missing token) / 4503 (production, token configured hi nahi). Unaithorized connection ko scanner data kabhi nahi milta.
- **Exchange credentials:** is build mein handle hi nahi hote — koi API key accept/store/return nahi hoti (encryption isiliye N/A hai). Live order placement code mein refuse hota hai.
- **SQL:** SQLAlchemy ORM parameterized queries (raw SQL sirf literal `SELECT 1` health probe).
- **CORS:** sirf `localhost:18102` origins.
- Single operator token hai — RBAC/user sessions/rate-limiting abhi nahi hain (documented limitation, §9).

## 8. Tests, dependencies aur CI (current verified numbers)

**Local (is PC par, is update ke saath):**
- `python -m pytest tests advanced-arbitrage-terminal/backend/tests -q` → **73 passed** (20 pre-existing Pushkar tests + 53 AAT tests, jinmein 40 regression tests: 17 PR-review findings + 7 accounting + 6 funding settlement-ID + 10 auth gates). Koi existing test weaken/delete nahi hua.
- `npm run build` (frontend) → **PASS** (vite 7.3.8 + plugin-react 5, ~155 kB JS).

**Dependencies (is update mein pinned):**
- Backend `requirements.txt`: saari direct deps exact versions par pinned jo lokal + CI par tested hain — fastapi 0.168.1, starlette 1.10.0 (explicit transitive pin), uvicorn 0.34.2, pydantic 2.11.5, requests 2.34.2, python-dotenv 1.2.4, SQLAlchemy 2.1.10, psycopg[binary] 3.3.10, redis 8.2.1, httpx 0.28.1, pytest 9.2.0.
- Frontend: `package-lock.json` commit kiya gaya; Dockerfile ab `npm ci` (deterministic) use karta hai, base `node:22-alpine`.
- **Audit results (actual, invent nahi kiye):** pehle pip-audit ne starlette 0.46.2 mein **14 known vulnerabilities** payi (fastapi 0.115.12 ke starlette constraint ke andar koi fix nahi tha) — isiliye fastapi/starlette upgrade karke full suite dobara green kiya gaya. Upgrade ke baad `pip-audit -r requirements.txt` → **No known vulnerabilities found**. `npm audit` pehle vite5/esbuild par 1 moderate + 1 high dikha raha tha; vite 7.3.8 upgrade ke baad → **0 vulnerabilities**. Dono checks ab CI ke naye `dependency-audit` job mein hain (moderate+ par fail) — results chhupaye nahi jaate.

**GitHub CI (PR #2):** secret-guard, python-tests, frontend-build, docker-config, docker-build, test-report + **naya dependency-audit** job. Pichle HEAD (`e659500`) par pehle 6 green the; is commit ke CI ka status PR checks par live hai.

## 9. Abhi kya baaki hai (honest limitations — koi overclaim nahi)

1. **Live PostgreSQL/Redis end-to-end UNVERIFIED:** is PC par Docker/servers/psycopg nahi hain. Persistence SQLite file + CI docker-build/config se proven hai, lekin asal `docker compose up` par `/api/system/health` mein `persistence_connected: true` + `redis_connected: true` confirm karna deploy-time check hai. Iske bina "production persistence ready" claim nahi kiya ja sakta.
2. **Startup hydration:** persisted positions/balances restart par in-memory account mein load nahi hote (funding settlement keys iska exception hain — wo resync hote hain). Restart par paper portfolio reset hoga jab tak positions hydration na bane.
3. **VPS deployment pending:** `advanced-arbitrage.akpterminal.tech` ke liye VPS IP/host, DNS A record, free ports 18101/18102 confirm, existing proxy config backup — sab operator steps, is PC se koi production access nahi hua. Deploy/rollback workflows (`deploy.yml`/`rollback.yml`, repo root) sirf manual `workflow_dispatch` hain.
4. **Live trading band hai (by design):** PAPER-only build. Exchange API keys, live placement, cross-exchange execution intentionally nahi hain. Spot borrowing verify hone ke baad hi Scenario B on hoga (abhi teeno gates band hain).
5. **Market data:** public REST adapters (Binance depth/funding, Bybit top-of-book); full incremental WebSocket order-book sync engine next increment hai. Feed fail ho to error explicitly dikhta hai. Scanner book freshness (`ts_ms`) record hoti hai lekin abhi reject threshold enforce nahi hota — execution hamesha fresh book fetch karta hai.
6. **Auth:** single operator token (fail-closed production). Full user/role/session/rate-limit system future work hai. Containers default root user par chalte hain (non-root USER pending hardening).
7. **Partial-close (`UNMATCHED`)** positions ke liye operator handling endpoints limited hain; partial close par risk counters full decrement hote hain (audit-noted).
8. **AI assistant:** rule-based traceable explain layer (koi LLM key nahi); trade authorise nahi kar sakta.

## 10. Commit history (branch feature/advanced-arbitrage-terminal)

| Commit | Kaam |
|---|---|
| `fd649df` | chore: add AKP hybrid workflow kit |
| `da14daa` | feat: add isolated Advanced Arbitrage Terminal (PAPER) |
| `83ab035` | fix: make AAT compose .env file optional for CI validation |
| `598abd6` | docs: add advanced arbitrage terminal implementation report (ye report pehli baar) |
| `d7b95f1` | fix: address PR #2 review findings (OMS partial-leg, daily-loss wiring, Scenario-B gate, double-close, fail-closed auth, PostgreSQL/Redis wiring, backtest JSON) |
| `9cd6e65` | fix: correct entry/exit fee accounting and funding idempotency |
| `e659500` | fix: require exchange settlement_id and persist funding dedup |
| *(is update ka commit)* | fix: production auth gates (portfolio + WS), pinned/locked dependencies + CI dependency-audit, REPORT.md refresh |

## 11. Detailed audit evidence

`FINAL_AUDIT_REPORT.md` (isi folder) mein har defect ka root cause, exact fix, tests aur verification evidence hai — §2 funding addenda, §4 entry-fee addendum, §6 persistence, §8 exit-fee. Ye REPORT.md usi ka summary hai; conflict ho to code + tests + FINAL_AUDIT_REPORT hamesha jeetega.

---

*Ye report `advanced-arbitrage-terminal/REPORT.md` mein hai. Architecture/deploy details `README.md`, Phase-1 audit `AUDIT.md`, defect evidence `FINAL_AUDIT_REPORT.md` mein.*
