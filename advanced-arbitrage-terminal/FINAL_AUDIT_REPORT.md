# FINAL AUDIT REPORT — PR #2 important findings fix

- **PR:** #2 `feature/advanced-arbitrage-terminal` → `main` (not merged; this fix is a new commit on the same branch)
- **Date:** 2026-12-15
- **Mode:** PAPER only. No live orders, no exchange credentials, no production access.
- **Isolation:** all changes inside `advanced-arbitrage-terminal/`. Existing Pushkar / Crypto Arbitrage 2 code, data, config and credentials untouched (verified via `git status` — only AAT paths changed).

Each finding below states root cause, exact fix, and the regression test(s) that pin it.
**No finding is marked fixed without a passing test listed under it.**

---

## 1. OMS partial-leg safety — FIXED

- **Root cause:** `unmatched = leg1.qty - leg2.qty` went negative when leg 1 partially filled and leg 2 filled fully; a hedge for a negative quantity filled 0, and `0 >= negative` passed the hedge check → pair falsely reported `CLOSED_OUT` while the leg-2 exposure remained invisible (no position, no residual record). Reproduced in review: leg1 PARTIAL 0.01, leg2 FILLED 0.1, state CLOSED_OUT, hedge 0, position None.
- **Fix (`backend/app/oms.py`, rewritten):**
  - Scenario is allowlisted; unknown scenarios raise `ValueError`; non-positive qty rejected.
  - Matched quantity (`min(leg1, leg2)`) opens a paper position carrying the pair's full entry-side fees (see §4 addendum: leg fees + hedge fee, so realized PnL at close = balance delta − funding).
  - Signed residual is hedged by reversing whichever leg **over-filled** (correct market, opposite side, always positive quantity).
  - Pair reaches `COMPLETE`/`CLOSED_OUT` only when `residual_unhedged_qty == 0`; otherwise `ESCALATED` with the residual recorded (also surfaced in `reconcile()["unhedged_pairs"]`).
  - Explicit recovery: `OMS.recover_unmatched()` re-attempts **only** the recorded residual hedge (new hedge order id per attempt, no leg re-execution, no blind retries); no-op unless ESCALATED. New endpoint `POST /api/paper/pairs/{pair_id}/recover`.
  - Zero-fill leg 2 with full leg 1 → hedge leg 1 fully → `CLOSED_OUT`, no position.
- **Behaviour-change note:** the pre-existing test `test_failed_second_leg_triggers_controlled_hedge_not_blind_retry` expected “no position” for a partial leg 2; it now expects a matched-quantity (0.01) position with the 0.09 residual hedged — that is the corrected semantics.
- **Tests:** `test_partial_leg1_full_leg2_hedges_overfilled_leg2_not_false_closed_out`, `test_failed_hedge_escalates_with_residual_then_recovery_resolves`, `test_zero_second_leg_flattens_leg1_closed_out_no_position` — PASS.

## 2. Daily-loss risk control wiring — FIXED

- **Root cause:** `record_realized_pnl()` was only called from tests; the API had no close endpoint, so `realized_pnl_today_usd` stayed 0 through the API and the circuit breaker could never trip. `open_positions`/`allocated_capital_usd` were only ever incremented.
- **Fix (`backend/app/main.py`):**
  - Every execution path (`POST /api/paper/orders/pair`) goes through `risk.check_new_trade(...)` — kill switch, daily-loss breaker, exposure/capital/depth/slippage limits — with no bypass parameter.
  - New `POST /api/paper/positions/{id}/close`: first close records `net_pnl_usd` (trading PnL + accrued funding) into the risk state **once**, decrements `open_positions` and `allocated_capital_usd`.
  - New `POST /api/paper/positions/{id}/funding`: accrues funding on the position; it enters daily PnL at close (documented, no double count). **Addendum (independent-audit fix):** settlements are now idempotent — `settlement_id` recorded per position in `PaperAccount._funding_settlements`; a duplicate returns `duplicate: true` with 0.0 and changes neither balance, cumulative funding, nor the close-time daily-PnL credit. **Second addendum (mandatory settlement_id + durable ledger):** the earlier `auto:{rate}:{price}` fallback key was removed — two genuine settlements can share identical rate and price, and a derived key wrongly rejected the second. `settlement_id` is now **mandatory** (missing/empty/whitespace → HTTP 422) and must be the exchange's own settlement timestamp/unique id; it is never generated from rate/price server-side. Dedup key is `(position_id, settlement_id)`, checked against both the in-memory set and the durable `aat_funding_settlements` table (`backend/app/persistence.py`, PK `(position_id, settlement_id)`, mirrored in `migrations/001_init.sql`), so duplicate protection survives restarts; the API lifespan also resyncs persisted keys into the in-memory set at startup.
  - ESCALATED pairs add residual unhedged exposure to `risk.unhedged_exposure_usd` (which itself blocks new trades); recovery reduces it.
- **Tests:** `test_daily_loss_breaker_blocks_api_execution` (−$600 recorded → API pair POST = 403 “Daily loss…”, no position), `test_close_via_api_feeds_daily_pnl_once_and_decrements_counters` — PASS. Funding idempotency: `test_funding_duplicate_settlement_id_is_ignored`, `test_funding_endpoint_duplicate_request_is_noop` — PASS (duplicate settled twice at unit reproduction before fix: $10.05 credited twice, cumulative $20.10). Mandatory-id/durable-ledger regressions (`backend/tests/test_funding_settlement_idempotency.py`): `test_missing_or_empty_settlement_id_rejected_422` (missing/empty/whitespace/null → 422, zero credit), `test_same_settlement_id_twice_second_credits_zero`, `test_same_rate_and_price_different_ids_both_credited`, `test_same_settlement_id_on_different_positions_independent`, `test_duplicate_protection_survives_restart_via_repository` (in-memory set cleared → durable ledger still rejects), `test_repository_funding_ledger_survives_new_instance` (new engine on same DB file) — PASS. Note: one assertion block in `test_funding_endpoint_duplicate_request_is_noop` that covered the removed derived-key fallback was updated to the mandatory-id contract (422 without id; new explicit id credited; resubmit duplicate) — coverage strengthened, not weakened.

## 3. Scenario-B execution gate — FIXED

- **Root cause:** the spot-borrowing gate (`allow_short_spot() == False`) was applied only in the scanner; `POST /api/paper/orders/pair` passed the user-supplied `scenario` unchecked into the OMS.
- **Fix:** API-level `_check_scenario_gate()` (allowlist → 422; Scenario B without verified borrowing → 403) **before** any book fetch, plus defence-in-depth in `OMS.execute_pair(..., allow_short_spot=False)` raising `PermissionError` for Scenario B unless explicitly allowed.
- **Tests:** `test_scenario_b_blocked_at_oms_and_api` (OMS raises, zero fills/positions; unknown scenario raises), `test_scenario_b_blocked_via_api` (403 / 422) — PASS.

## 4. Paper double-close accounting — FIXED

- **Root cause:** `close_position` had no status guard and used fresh random close-leg ids, so a second call re-simulated both legs and re-booked the full PnL (reproduced in review: balance decremented twice).
- **Fix (`backend/app/paper.py`):** non-OPEN positions short-circuit (`already_closed: true`, zero PnL, no fills/fees). Close-leg ids are deterministic per position (`close:{position_id}:spot|perp`) so fill-level retries are idempotent too. PnL is now computed on **filled** quantities; incomplete close books only the filled portion and leaves the position `UNMATCHED` (never silently CLOSED).
- **Tests:** `test_double_close_never_double_books_pnl` (unit) + API-level assertions in `test_close_via_api_feeds_daily_pnl_once_and_decrements_counters` — PASS.
- **Addendum — entry-fee accounting (independent audit of `d7b95f1`, reproduced defect):** `simulate_leg` tracked fees in `fees_paid_usd` but never deducted them from `balance_usd`, and realized PnL at close subtracted only exit fees — flat-market round trips overstated balance/PnL by the entry fees. **Fix:** every fill deducts its fee from balance exactly once inside `simulate_leg` (the `_orders` idempotency map makes retries free; partial fills charge on filled qty only). `close_position` now books `realized = price_pnl − entry_charge − exit_fees` (entry pro-rated by closed fraction; balance at close moves by price PnL only, since all fees were already cash-deducted at fill time). Invariant pinned by tests: full round trip ⇒ `balance_delta == net_pnl_usd` and `realized_delta == net_pnl_usd − funding`. OMS attributes the full pair leg fees + hedge fee to `position.entry_fees_usd` (residual hedge is part of the same trade), so partial-fill pairs satisfy the same invariant. **Tests:** `test_entry_fees_deducted_from_balance_exactly_once`, `test_partial_fill_fees_charged_once_on_filled_qty_incl_hedge`, `test_round_trip_balance_equals_net_pnl_and_realized_includes_entry_fees` — PASS.

## 5. Authentication fail-closed — FIXED

- **Root cause:** `_check_admin` was a no-op when `AAT_ADMIN_TOKEN` was unset — the shipped `.env.example` default — while nginx proxies `/api/` publicly in Docker.
- **Fix:**
  - `Settings.is_production` (new `AAT_ENV=production` field **or** a PostgreSQL `database_url` — the latter is always true in the compose stack) makes mutating endpoints return **503** when no token is configured.
  - Token comparison is constant-time (SHA-256 + `hmac.compare_digest`).
  - `.env.example` now marks `AAT_ADMIN_TOKEN` as required-in-production; `scripts/deploy_new_stack.sh` refuses to deploy with an empty token or the placeholder DB password.
  - Local development (sqlite + development env + no token) unchanged.
- **Tests:** `test_auth_fails_closed_in_production_without_token` (503, kill switch untouched), `test_auth_token_enforced_when_set` (401 wrong/missing, 200 correct), `test_production_detection_via_postgres_url` — PASS.
- **Note:** adding `AAT_ENV: production` to `docker-compose.yml` was permission-denied by the session’s production-deploy guard and was intentionally not forced. Fail-closed protection does **not** depend on it: the compose PostgreSQL URL already triggers `is_production`. Operators may add `AAT_ENV` explicitly.

## 6. PostgreSQL + Redis integration — IMPLEMENTED, LIVE E2E BLOCKED LOCALLY

- **Root cause:** compose provisioned Postgres/Redis but no code connected to either; migrations were never applied; all paper state was in-memory.
- **Fix:**
  - New `backend/app/persistence.py`: SQLAlchemy repository (`aat_paper_accounts`, `aat_paper_positions`, `aat_paper_fills`, `aat_audit_log`, `aat_funding_settlements` — mirroring `migrations/001_init.sql`, AAT database only). `create_all` applies schema; upserts for account/positions/fills; audit log; durable funding-settlement ledger (see §2 second addendum). psycopg imported lazily by SQLAlchemy only on actual PostgreSQL connect.
  - Wired into the API lifespan + pair/close/funding/recover paths (best-effort writes; failures logged, never break PAPER simulation). `/api/system/health` now reports `persistence_connected`.
  - New `backend/app/cache.py`: Redis short-TTL (5 s) cache used **only** for read-only scanner snapshots in `GET /api/opportunities` — execution always fetches fresh books. Fail-open on Redis errors; health reports `redis_connected`.
- **Tests:** `test_repository_roundtrip_and_restart_recovery` (write → dispose → new instance → read back from same DB file), `test_api_persists_pair_to_repository` (API pair POST persists fills + position), `test_cache_roundtrip_and_fail_open` (fake client + broken client), `test_system_health_reports_persistence_and_redis_state` — PASS against SQLite + fake Redis.
- **NOT verified (honest blocker):** live PostgreSQL 16 / Redis 7 end-to-end. This Windows PC has no Docker, no PostgreSQL/Redis servers, and no `psycopg` driver installed (CLAUDE.md §6: state explicitly, point to CI). Docker/CI jobs (`docker-build`, `docker-config`) validate images/compose but do not run the stack. **Run the compose stack once on the VPS (or any Docker host) and confirm `/api/system/health` shows `persistence_connected: true` and `redis_connected: true` before claiming production persistence.** Until then, restart-recovery is proven only at repository level (SQLite file), while in-process paper state beyond what is persisted still resets on restart.

## 7. Backtest infinity / JSON error — FIXED

- **Root cause:** all-winning backtests set `profit_factor = float("inf")`; Starlette’s `JSONResponse(allow_nan=False)` raised `ValueError` → HTTP 500 (reproduced in review).
- **Fix (`backend/app/backtest.py`):** profit factor is `None` (JSON null) when wins exist but losses are zero, `0.0` when there are no wins; `BacktestResult.__post_init__` sanitises every float field to a finite value. Frontend already renders the backtest JSON generically (null-safe).
- **Tests:** `test_all_winning_backtest_profit_factor_is_null_not_inf`, `test_backtest_api_all_winning_returns_200_json` — PASS.

## 8. Exit-fee pricing — FIXED (addendum, independent-audit defect)

- **Root cause:** `calculations.evaluate()` priced **both** legs' exit fees off `sell_price` (“conservative placeholder” that was never replaced), misstating net profit / break-even / ROI / score whenever spot ≠ perp (quantified in audit: at a 5% perp premium, exit fees $0.8137 reported vs $0.7754 correct). Funding income in Scenario B was likewise priced off the spot sell price instead of the perp price.
- **Fix (`backend/app/calculations.py`):** exit fees are now `exec_qty × (spot_mid × spot_taker + perp_mid × perp_taker)` — each leg at its **own** market's converged mid reference, independent of scenario direction. Funding/financing now use the perp reference price (sold leg in A, bought leg in B).
- **Tests:** `test_exit_fees_scenario_a_five_percent_premium` (5% premium; exact expected exit fees, old value explicitly rejected, net identity), `test_exit_fees_scenario_b_perp_discount_and_funding_price` (Scenario B chosen; exact exit fees + funding priced at perp ask) — PASS.

---

## Test evidence (2026-12-15, local; funding settlement_id fix rerun)

| Check | Command | Result |
|---|---|---|
| Full backend suites | `python -m pytest tests advanced-arbitrage-terminal/backend/tests -q -p no:cacheprovider` | **63 passed** (20 pre-existing + 43 AAT incl. 30 regression tests: 17 from `d7b95f1` + 7 accounting tests + 6 mandatory settlement_id / durable-ledger tests), 1 warning (starlette deprecation) |
| Frontend production build | `npm run build` (in `advanced-arbitrage-terminal/frontend`) | **PASS** — `tsc -b && vite build`, 155.34 kB JS / 50.05 kB gzip |
| Frontend module count | NAV list inspection | **21 modules** present (unchanged) |
| Compose validation | YAML parse (no Docker CLI locally); structure printed | **PASS** — project `advanced-arbitrage-terminal`, services `aat-backend/aat-frontend/aat-postgres/aat-redis`. `docker compose config` itself runs in CI (`docker-config` job). |
| Byte-compile | `python -m py_compile backend/app/*.py` | PASS |
| Live PostgreSQL/Redis e2e | — | **NOT RUN — no Docker/servers/psycopg on this PC** (see finding 6) |

Bonus nit fixed opportunistically: `/ws/scanner` now runs the blocking scan via `asyncio.to_thread` instead of stalling the event loop.

## Remaining blockers / follow-ups

1. **Live DB/Redis verification** on a Docker host (finding 6) — required before claiming production persistence. Also outstanding from the independent audit: startup hydration (persisted position/balance rows are not loaded back into the in-memory account on restart — funding-settlement keys are the exception, resynced at startup per §2) and DB reconnect if the database is down at startup.
2. **Deployment prerequisites unchanged:** no VPS assigned yet; `advanced-arbitrage.akpterminal.tech` DNS/TLS pending; ports 18101/18102 free-check; Caddy backup before additive route. Phase 8 deploy NOT executed from this session.
3. **One review nit remains** (not in the original 7): shared `explanation` state between Trading Terminal / AI Assistant views in `App.tsx`. (The exit-fee nit is now fixed — see §8.)
4. Partial-close positions (`UNMATCHED`) need operator-driven handling beyond the current endpoint set; `recover_unmatched` covers pair residuals, not partial closes. Related audit note: a partial close still decrements risk counters in full; entry fees are realized pro-rated by the closed fraction.
5. `docker-compose.yml` `AAT_ENV` addition was permission-denied in-session (see finding 5 note); protection works via PostgreSQL-URL detection meanwhile.
6. LIVE-mode misconfiguration surfaces as HTTP 500 (unhandled `RuntimeError` from `require_paper`) rather than a clean 403 — execution is still blocked before any fill (verified); polish only.

## Recommendation

All 7 original important findings plus the 3 accounting defects from the independent audit of `d7b95f1` (entry-fee accounting §4 addendum, funding idempotency §2 addendum — now with mandatory exchange `settlement_id` and durable ledger, exit-fee pricing §8) now have reproducible passing regression tests (**63 passed locally**, frontend build PASS). PR #2 is ready for re-review/merge consideration once CI is green on this commit — with the explicit caveats that live PostgreSQL/Redis end-to-end verification and position startup hydration (blocker 1) and the VPS/DNS items (blocker 2) remain open, and **no production-readiness claim is made**. Live trading remains disabled; PAPER only.
