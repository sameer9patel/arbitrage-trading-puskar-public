"""AAT API — PAPER trading only. Live execution is disabled in this build.

Run (local dev):  uvicorn app.main:app --port 18101
Exchange secrets are never accepted by, stored in, or returned from this API
in this build. Mutating endpoints require X-AAT-Token; in production
(AAT_ENV=production or a PostgreSQL URL) they FAIL CLOSED when
AAT_ADMIN_TOKEN is unset (PR #2 finding 5).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import asdict

from fastapi import FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from .backtest import Bar, run_backtest
from .cache import SpotCache
from .calculations import CostAssumptions, FeeSchedule, book_is_stale, evaluate
from .config import settings
from .exchange_adapters import BinancePublicAdapter, allow_short_spot
from .oms import ALLOWED_SCENARIOS, OMS, PairOrder
from .paper import PaperAccount
from .persistence import AatRepository, build_repository, hydrate_account
from .risk import RiskLimits, RiskState

log = logging.getLogger(__name__)

# Stable account identity (Phase 4J): a fixed id lets startup hydration
# recover the persisted paper account across restarts. The balance is the
# initial 100k; in production deployments hydration overwrites it from
# PostgreSQL during lifespan startup.
account = PaperAccount(account_id=settings.paper_account_id, balance_usd=100_000.0)
oms = OMS(account)
risk = RiskState()
adapter = BinancePublicAdapter()
cache = SpotCache(settings.redis_url)
repo: AatRepository | None = None
_started = time.time()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global repo
    repo = build_repository(settings.database_url)
    # Startup recovery (Phase 4J): in production deployments (AAT_ENV=
    # production or a PostgreSQL URL) hydrate the paper account from the
    # database — creating the initial row exactly once on first startup —
    # so balance, positions, fills and funding keys survive restarts.
    # Local dev (SQLite) keeps the legacy in-memory behaviour for backward
    # compatibility. A database outage must not crash startup: hydration
    # failure is logged and the in-memory account is used.
    if repo is not None and repo.connected:
        try:
            if settings.is_production:
                if hydrate_account(account, repo, settings.paper_account_id):
                    # Phase 4L: rebuild derived OMS/risk state from the
                    # hydrated records so counters and pair recovery are
                    # correct after a restart.
                    _rebuild_risk_counters()
                    restored = _restore_pairs()
                    log.info("AAT paper account %s hydrated from database "
                             "(%d pairs restored)", account.account_id, restored)
            else:
                account._funding_settlements.update(
                    repo.load_funding_settlement_keys(account.account_id))
        except Exception as exc:
            log.warning("AAT startup hydration/resync failed (%s)", type(exc).__name__)
    elif settings.is_production:
        # Phase 4Q (P1): production without a connected repository must be
        # loud. Startup still succeeds (health must report the truth), but
        # every paper-state mutation will fail closed with HTTP 503 via
        # _require_persistence — nothing is silently accepted in-memory.
        log.error("AAT production persistence UNAVAILABLE at startup "
                  "(repo=%s); mutating paper endpoints will return 503",
                  "None" if repo is None else "disconnected")
    yield


app = FastAPI(title="Advanced Arbitrage Terminal", version="0.1.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:18102", "http://127.0.0.1:18102"],
                   allow_methods=["GET", "POST"], allow_headers=["*"])


def _admin_authorized(token: str | None) -> bool:
    """Single authorization decision shared by HTTP and WebSocket gates.

    Token configured -> constant-time compare must pass. No token
    configured -> authorised only outside production (local development);
    in production this FAILS CLOSED (finding 5)."""
    if settings.admin_token:
        presented = hashlib.sha256((token or "").encode()).digest()
        expected = hashlib.sha256(settings.admin_token.encode()).digest()
        return hmac.compare_digest(presented, expected)
    return not settings.is_production


def _check_admin(token: str | None) -> None:
    """Fail closed in production (finding 5); token required when configured."""
    if _admin_authorized(token):
        return
    if settings.admin_token:
        raise HTTPException(status_code=401, detail="Valid X-AAT-Token required for this endpoint")
    raise HTTPException(status_code=503,
                        detail="Endpoint disabled: AAT_ADMIN_TOKEN is not set in production")


# --- persistence helpers -------------------------------------------------------
# Phase 4J: a failed write must never silently report a successful mutation.
# When a repository is configured, writes are attempted; failures are logged
# and, in production deployments, surfaced to the caller as HTTP 503 (the
# mutation's in-memory effect is idempotent, so a client retry re-persists
# safely). Local dev keeps the legacy best-effort behaviour.
def _persistence_available() -> bool:
    return repo is not None and repo.connected


def _require_persistence(what: str) -> None:
    """Phase 4Q (P1): pre-mutation fail-closed gate for paper-state endpoints.

    In production a missing (repo is None) or disconnected repository must
    refuse the mutation BEFORE any in-memory state changes — never silently
    accept a production mutation without durable persistence. Local
    development keeps the legacy in-memory behaviour. Read-only endpoints,
    the kill switch, backtest and explain are deliberately not gated: they
    persist no paper state (and the kill switch must stay operable during
    a database outage).
    """
    if settings.is_production and not _persistence_available():
        raise HTTPException(
            status_code=503,
            detail=f"Paper-state persistence unavailable ({what}); mutation refused")


def _persist_guard(what: str) -> bool:
    """True if persistence should proceed; raises 503 in production when a
    configured repository is unavailable."""
    if repo is None:
        if settings.is_production:  # Phase 4Q: None is unavailable, not "skip"
            raise HTTPException(
                status_code=503,
                detail=f"Paper-state persistence unavailable ({what}); mutation not confirmed durable")
        return False
    if not repo.connected:
        if settings.is_production:
            raise HTTPException(
                status_code=503,
                detail=f"Paper-state persistence unavailable ({what}); mutation not confirmed durable")
        log.warning("AAT persist %s skipped: repository not connected", what)
        return False
    return True


def _persist_failed(what: str, exc: Exception) -> None:
    log.warning("AAT persist %s failed (%s)", what, type(exc).__name__)
    if settings.is_production:
        raise HTTPException(
            status_code=503,
            detail=f"Paper-state persistence failed ({what}); mutation not confirmed durable")


def _persist_account() -> None:
    if not _persist_guard("account"):
        return
    try:
        repo.upsert_account(account)
    except Exception as exc:
        _persist_failed("account", exc)


def _persist_fill(fill) -> None:
    if fill is None or not _persist_guard("fill"):
        return
    try:
        repo.save_fill(account.account_id, fill)
    except Exception as exc:
        _persist_failed("fill", exc)


def _persist_position(position) -> None:
    if position is None or not _persist_guard("position"):
        return
    try:
        repo.save_position(account.account_id, position)
    except Exception as exc:
        _persist_failed("position", exc)


def _rebuild_risk_counters() -> None:
    """Phase 4L: derive risk counters from current account positions.

    Pure assignment (never +=), so repeated hydration cannot double-count;
    CLOSED/UNMATCHED positions are excluded from open exposure.
    """
    open_positions = [p for p in account.positions if p.status == "OPEN"]
    risk.open_positions = len(open_positions)
    risk.allocated_capital_usd = sum(p.qty * p.spot_entry_price for p in open_positions)


def _restore_pairs() -> int:
    """Phase 4L: rebuild OMS pair state from durable pair rows.

    Restored pairs link to the same PaperFill/PaperPosition objects that
    hydration rebuilt, and re-register their client_order_id — so a
    post-restart retry cannot re-execute legs, and ESCALATED pairs remain
    recoverable via the recover endpoint.
    """
    if repo is None or not repo.connected:
        return 0
    fills_by_id = account._orders
    positions_by_id = {p.position_id: p for p in account.positions}
    restored = 0
    for r in repo.load_pairs(account.account_id):
        pair = PairOrder(
            pair_id=r["pair_id"], client_order_id=r["client_order_id"],
            symbol=r["symbol"], scenario=r["scenario"],
            leg1=fills_by_id.get(r["leg1_order_id"]) if r["leg1_order_id"] else None,
            leg2=fills_by_id.get(r["leg2_order_id"]) if r["leg2_order_id"] else None,
            hedge_fill=fills_by_id.get(r["hedge_order_id"]) if r["hedge_order_id"] else None,
            state=r["state"],
            position=positions_by_id.get(r["position_id"]) if r["position_id"] else None,
            notes=list(r["notes"] or []),
            unmatched_qty=float(r["unmatched_qty"] or 0.0),
            residual_unhedged_qty=float(r["residual_unhedged_qty"] or 0.0),
            hedge_market=r["hedge_market"], hedge_side=r["hedge_side"],
            hedge_attempts=int(r["hedge_attempts"] or 0), created=False)
        oms.pairs[pair.pair_id] = pair
        oms._by_client_id[pair.client_order_id] = pair
        restored += 1
    return restored


def _persist_pair(pair) -> None:
    _persist_account()
    for fill in (pair.leg1, pair.leg2, pair.hedge_fill):
        _persist_fill(fill)
    _persist_position(pair.position)
    if _persist_guard("pair"):
        try:
            repo.save_pair(account.account_id, pair)
        except Exception as exc:
            _persist_failed("pair", exc)
    if _persist_guard("audit"):
        try:
            repo.audit("pair_executed", {"pair_id": pair.pair_id, "state": pair.state,
                                         "client_order_id": pair.client_order_id})
        except Exception as exc:
            _persist_failed("audit", exc)


def scan(symbols: list[str], notional_usd: float, settlements: int, *, use_cache: bool = False) -> list[dict]:
    cache_key = None
    if use_cache and cache.configured:
        cache_key = f"scan:{','.join(symbols)}:{notional_usd}:{settlements}"
        hit = cache.get(cache_key)
        if hit:
            try:
                return json.loads(hit)
            except Exception:
                pass  # corrupt entry: fall through to a fresh scan
    out = []
    for symbol in symbols:
        try:
            spot = adapter.fetch_book(symbol, "spot")
            perp = adapter.fetch_book(symbol, "perp")
            funding = adapter.fetch_funding(symbol)
        except Exception as exc:  # stale/unavailable feed is reported, never faked
            out.append({"symbol": symbol, "error": f"Market data unavailable: {type(exc).__name__}"})
            continue
        now_ms = int(time.time() * 1000)
        if book_is_stale(spot, now_ms, settings.max_book_age_ms) or \
                book_is_stale(perp, now_ms, settings.max_book_age_ms):
            out.append({"symbol": symbol,
                        "error": f"Stale order book rejected (age limit {settings.max_book_age_ms}ms; "
                                 f"missing/future timestamps are treated as stale)"})
            continue
        opp = evaluate(symbol, spot, perp, notional_usd=notional_usd,
                       funding_rate=funding.rate, settlements_held=settlements,
                       allow_short_spot=allow_short_spot(adapter.name),
                       max_book_age_ms=settings.max_book_age_ms, now_ms=now_ms)
        if opp is None:
            out.append({"symbol": symbol, "error": "Insufficient/crossed book depth"})
        else:
            d = asdict(opp)
            d["funding_next_settlement_ms"] = funding.next_settlement_ms
            d["feed_ts_ms"] = max(spot.ts_ms, perp.ts_ms) or int(time.time() * 1000)
            out.append(d)
    out.sort(key=lambda r: r.get("score", -1), reverse=True)
    if cache_key:
        try:
            cache.set(cache_key, json.dumps(out, allow_nan=False), ttl_s=5)
        except Exception:
            pass
    return out


@app.get("/health")
def health():
    # Liveness stays HTTP 200 (compose/Docker healthcheck), but persistence
    # availability is reported explicitly (Phase 4Q): in production a
    # missing/disconnected repository means mutating endpoints return 503.
    return {"status": "ok", "mode": "PAPER", "live_trading_enabled": False,
            "service": "advanced-arbitrage-terminal", "uptime_s": round(time.time() - _started, 1),
            "persistence_connected": _persistence_available(),
            "persistence_required": settings.is_production}


@app.get("/api/system/health")
def system_health():
    return {"status": "ok", "mode": settings.trading_mode, "kill_switch": risk.kill_switch,
            "circuit_breaker_tripped": risk.daily_loss_circuit_breaker_tripped,
            "realized_pnl_today_usd": risk.realized_pnl_today_usd,
            "open_positions": risk.open_positions, "allocated_capital_usd": risk.allocated_capital_usd,
            "limits": asdict(risk.limits), "database_url_scheme": settings.database_url.split(":")[0],
            "persistence_connected": _persistence_available(),
            "persistence_required": settings.is_production,
            "redis_configured": cache.configured, "redis_connected": cache.ping()}


@app.get("/api/opportunities")
def opportunities(symbols: str = "BTCUSDT,ETHUSDT", notional_usd: float = 10_000.0, settlements: int = 1):
    syms = [s.strip().upper() for s in symbols.split(",") if s.strip()][:20]
    return {"mode": "PAPER", "generated_at_ms": int(time.time() * 1000),
            "opportunities": scan(syms, notional_usd, settlements, use_cache=True),
            "note": "Ranking is informational. Execution requires risk checks and fresh book depth."}


class PairRequest(BaseModel):
    client_order_id: str
    symbol: str = "BTCUSDT"
    notional_usd: float = 10_000.0
    scenario: str = "A_LONG_SPOT_SHORT_PERP"


def _check_scenario_gate(scenario: str) -> None:
    """Execution safety gate (finding 3): allowlist + verified-borrowing check."""
    if scenario not in ALLOWED_SCENARIOS:
        raise HTTPException(status_code=422, detail=f"Unknown scenario {scenario!r}")
    if scenario == "B_SHORT_SPOT_LONG_PERP" and not allow_short_spot(adapter.name):
        raise HTTPException(status_code=403,
                            detail="Scenario B blocked: spot borrowing is not verified for this adapter")


@app.post("/api/paper/orders/pair")
def paper_pair(req: PairRequest, x_aat_token: str | None = Header(default=None)):
    _check_admin(x_aat_token)
    settings.require_paper()
    _require_persistence("pair")  # Phase 4Q: fail closed before any mutation
    _check_scenario_gate(req.scenario)
    try:
        spot = adapter.fetch_book(req.symbol, "spot")
        perp = adapter.fetch_book(req.symbol, "perp")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Market data unavailable: {type(exc).__name__}")
    qty = req.notional_usd / ((spot.best_bid + perp.best_bid) / 2 or req.notional_usd)
    depth_usd = min(sum(l.price * l.qty for l in spot.bids), sum(l.price * l.qty for l in perp.bids))
    # Daily-loss breaker, kill switch, limits — every execution path goes
    # through this check with no bypass (findings 2 & 3).
    # Phase 4R: the risk check runs INSIDE oms.lock, immediately before
    # execution, so check + pair creation + counter increments are atomic
    # w.r.t. other pair submissions. Previously check_new_trade read the
    # counters outside the lock: two concurrent DISTINCT pairs could both
    # pass against the same stale counter and jointly exceed
    # max_open_positions (real limit bypass, reproduced in the 4R gate
    # audit). Market-data fetch above stays outside the lock (no I/O under
    # lock); persistence stays after lock release, as before.
    # Phase 4N.1 (unchanged): execution + create-only counter increments
    # atomically under the same lock, so a concurrent replay cannot flip
    # pair.created before the creating thread reads it, and two creators
    # cannot both increment.
    with oms.lock:
        ok, reasons = risk.check_new_trade(notional_usd=req.notional_usd, book_depth_usd=depth_usd, slippage_bps=2.0)
        if not ok:
            raise HTTPException(status_code=403, detail={"risk_blocked": reasons})
        try:
            pair = oms.execute_pair(client_order_id=req.client_order_id, symbol=req.symbol,
                                    scenario=req.scenario, qty=qty, spot_book=spot, perp_book=perp,
                                    now_ms=int(time.time() * 1000),
                                    allow_short_spot=allow_short_spot(adapter.name))
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        # Phase 4N (P1-B): risk counters move only for a genuinely new pair —
        # never for an idempotent replay (same-process or post-restart).
        if pair.created and pair.state == "COMPLETE" and pair.position:
            risk.open_positions += 1
            risk.allocated_capital_usd += pair.position.qty * pair.position.spot_entry_price
        if pair.created and pair.state == "ESCALATED" and pair.residual_unhedged_qty > 0:
            ref_price = (spot.best_bid + perp.best_bid) / 2 or spot.best_bid or perp.best_bid
            risk.unhedged_exposure_usd += pair.residual_unhedged_qty * ref_price
    _persist_pair(pair)
    return {"pair_id": pair.pair_id, "state": pair.state, "notes": pair.notes,
            "leg1": asdict(pair.leg1) if pair.leg1 else None, "leg2": asdict(pair.leg2) if pair.leg2 else None,
            "hedge": asdict(pair.hedge_fill) if pair.hedge_fill else None,
            "unmatched_qty": pair.unmatched_qty,
            "residual_unhedged_qty": pair.residual_unhedged_qty,
            "position": asdict(pair.position) if pair.position else None}


def _find_position(position_id: str):
    for pos in account.positions:
        if pos.position_id == position_id:
            return pos
    return None


@app.post("/api/paper/positions/{position_id}/close")
def close_paper_position(position_id: str, x_aat_token: str | None = Header(default=None)):
    """Close a paper position; realized PnL (incl. accrued funding) is fed
    into the daily-loss risk state exactly once (findings 2 & 4)."""
    _check_admin(x_aat_token)
    settings.require_paper()
    _require_persistence("close")  # Phase 4Q: fail closed before any mutation
    position = _find_position(position_id)
    if position is None:
        raise HTTPException(status_code=404, detail="Position not found")
    try:
        spot = adapter.fetch_book(position.symbol, "spot")
        perp = adapter.fetch_book(position.symbol, "perp")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Market data unavailable: {type(exc).__name__}")
    # Phase 4N.2: serialize close execution + risk-counter updates under the
    # OMS lock. Without it, concurrent closes of the same position can all
    # pass the OPEN check in PaperAccount.close_position and execute the
    # close repeatedly (duplicate fills/fees/PnL, repeated risk updates).
    # Market-data fetch above stays outside the lock (network I/O).
    with oms.lock:
        allocated = position.qty * position.spot_entry_price
        result = account.close_position(position, spot, perp)
        if not result["already_closed"]:
            risk.record_realized_pnl(result["net_pnl_usd"])
            risk.open_positions = max(0, risk.open_positions - 1)
            risk.allocated_capital_usd = max(0.0, risk.allocated_capital_usd - allocated)
    _persist_position(position)
    _persist_account()
    return {"position_id": position.position_id, "status": position.status, **result}


class FundingRequest(BaseModel):
    funding_rate: float
    perp_price: float
    # MANDATORY idempotency key: the exchange's own funding settlement
    # timestamp or unique settlement identifier (e.g. Binance
    # nextFundingTime for that settlement). The server NEVER derives an
    # id from rate/price — two genuine settlements can share identical
    # rate and price, and a derived key would wrongly reject the second.
    # Missing/empty -> HTTP 422 (pydantic required + min_length).
    settlement_id: str = Field(..., min_length=1,
                               description="Exchange funding settlement timestamp or unique settlement id")


@app.post("/api/paper/positions/{position_id}/funding")
def apply_position_funding(position_id: str, req: FundingRequest,
                           x_aat_token: str | None = Header(default=None)):
    """Accrue one funding settlement on an OPEN paper position. The amount
    enters the daily-loss risk state when the position closes (net PnL).

    Idempotent (funding fix): settlement_id is mandatory (422 when
    missing/empty) and must be the exchange's settlement timestamp/unique
    id — never derived from rate/price server-side. Dedup key is
    (position_id, settlement_id), checked against BOTH the in-memory set
    and the durable aat_funding_settlements ledger, so protection
    survives restarts. A duplicate returns duplicate=true, credits 0.0,
    and changes neither balance nor cumulative funding."""
    _check_admin(x_aat_token)
    settings.require_paper()
    _require_persistence("funding settlement")  # Phase 4Q: fail closed before any mutation
    position = _find_position(position_id)
    if position is None:
        raise HTTPException(status_code=404, detail="Position not found")
    settlement_id = req.settlement_id.strip()
    if not settlement_id:
        raise HTTPException(status_code=422, detail="settlement_id must be a non-empty exchange settlement identifier")
    # Phase 4R: dedup-check -> ledger-record -> apply sequence runs under
    # oms.lock (same lock as pair execute / close / recover). Without it a
    # concurrent close could land between the ledger commit and
    # apply_funding: the row would be durably recorded but never credited
    # in-memory, and hydration would later credit the balance without the
    # realized/daily-PnL booking. Holding the lock makes check+record+apply
    # atomic w.r.t. close; persistence stays after lock release (as in the
    # other endpoints). RLock: re-entry from OMS internals is safe.
    with oms.lock:
        key = account.funding_key(position, settlement_id)
        duplicate = account.has_seen_funding(key)
        if not duplicate and repo is not None and repo.connected:
            try:
                duplicate = repo.funding_settlement_exists(position.position_id, settlement_id)
            except Exception as exc:
                log.warning("AAT funding dedup check failed (%s)", type(exc).__name__)
                duplicate = False
            if duplicate:
                account._funding_settlements.add(key)  # resync memory from durable ledger
        received = 0.0
        if not duplicate and position.status == "OPEN":
            # Phase 4L record-first ordering: the durable ledger row is written
            # BEFORE any balance moves. Ledger failure in production 503s with
            # zero balance effect (safe retry with the same settlement_id); a
            # crash after the ledger commit is repaired exactly once by the
            # hydration reconciliation in persistence.hydrate_account. A
            # settlement therefore can never credit twice. (Amount mirrors
            # PaperAccount.apply_funding's formula exactly.)
            if repo is not None and repo.connected:
                amount = (-req.funding_rate if position.perp_side == "BUY"
                          else req.funding_rate) * req.perp_price * position.qty
                try:
                    recorded = repo.record_funding_settlement(
                        account.account_id, position.position_id, settlement_id,
                        req.funding_rate, req.perp_price, amount)
                except Exception as exc:
                    _persist_failed("funding settlement", exc)  # raises in production
                    recorded = True  # dev legacy: in-memory only
                if not recorded:
                    duplicate = True  # lost a concurrent-insert race: already applied
                    account._funding_settlements.add(key)
            if not duplicate:
                received = account.apply_funding(position, req.funding_rate, req.perp_price,
                                                 settlement_id=settlement_id)
    _persist_position(position)
    _persist_account()
    return {"position_id": position.position_id, "funding_received_usd": received,
            "cumulative_funding_usd": position.funding_received_usd, "status": position.status,
            "settlement_id": settlement_id, "duplicate": duplicate}


@app.post("/api/paper/pairs/{pair_id}/recover")
def recover_pair(pair_id: str, x_aat_token: str | None = Header(default=None)):
    """Controlled hedge recovery for an ESCALATED pair (finding 1)."""
    _check_admin(x_aat_token)
    settings.require_paper()
    _require_persistence("pair recovery")  # Phase 4Q: fail closed before any mutation
    pair = oms.pairs.get(pair_id)
    if pair is None:
        raise HTTPException(status_code=404, detail="Pair not found")
    try:
        spot = adapter.fetch_book(pair.symbol, "spot")
        perp = adapter.fetch_book(pair.symbol, "perp")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Market data unavailable: {type(exc).__name__}")
    # Phase 4N.2: the before-read, recovery, and counter decrement must be
    # atomic under the OMS lock — otherwise concurrent recoveries each read
    # the pre-recovery residual and decrement the counter multiple times for
    # one hedge. (recover_unmatched re-acquires the same RLock.)
    with oms.lock:
        before = pair.residual_unhedged_qty
        pair = oms.recover_unmatched(pair_id, spot_book=spot, perp_book=perp)
        hedged_now = before - pair.residual_unhedged_qty
        if hedged_now > 0:
            ref_price = (spot.best_bid + perp.best_bid) / 2 or spot.best_bid or perp.best_bid
            risk.unhedged_exposure_usd = max(0.0, risk.unhedged_exposure_usd - hedged_now * ref_price)
    _persist_pair(pair)
    return {"pair_id": pair.pair_id, "state": pair.state, "notes": pair.notes,
            "residual_unhedged_qty": pair.residual_unhedged_qty,
            "hedge_attempts": pair.hedge_attempts}


@app.get("/api/paper/portfolio")
def paper_portfolio(x_aat_token: str | None = Header(default=None)):
    # Same gate as mutating endpoints (audit MEDIUM 1): in production the
    # portfolio (positions/fills/balances) is never exposed unauthenticated.
    # Local development (no token configured, non-production) still works
    # with no header; the deployed UI already sends X-AAT-Token.
    _check_admin(x_aat_token)
    return {"account_id": account.account_id, "balance_usd": account.balance_usd,
            "realized_pnl_usd": account.realized_pnl_usd, "funding_received_usd": account.funding_received_usd,
            "fees_paid_usd": account.fees_paid_usd,
            "positions": [asdict(p) for p in account.positions],
            "fills": [asdict(f) for f in account.fills[-50:]],
            "reconciliation": oms.reconcile()}


class KillRequest(BaseModel):
    enabled: bool


@app.post("/api/risk/kill-switch")
def kill_switch(req: KillRequest, x_aat_token: str | None = Header(default=None)):
    _check_admin(x_aat_token)
    if req.enabled:
        risk.trip_kill_switch()
    else:
        risk.reset_kill_switch()
    return {"kill_switch": risk.kill_switch}


class ExplainRequest(BaseModel):
    symbol: str = "BTCUSDT"
    notional_usd: float = 10_000.0


@app.post("/api/analysis/explain")
def explain(req: ExplainRequest):
    """Rule-based, traceable explanation layer (no LLM key required).
    It explains inputs; it never authorises a trade and cannot bypass risk."""
    rows = scan([req.symbol.upper()], req.notional_usd, 1)
    row = rows[0] if rows else {}
    if "error" in row:
        return {"symbol": req.symbol, "verdict": "NO_TRADE_DATA_UNAVAILABLE",
                "explanation": row["error"], "trace": {"input": req.model_dump()}}
    checks = []
    checks.append(f"Gross spread ${row['gross_spread_usd']:.2f} on executable qty {row['executable_qty']:.6f}")
    checks.append(f"Costs: entry ${row['entry_fees_usd']:.2f} + exit ${row['exit_fees_usd']:.2f} "
                  f"+ slippage ${row['slippage_usd']:.2f} + borrow ${row['borrow_cost_usd']:.2f}")
    checks.append(f"Funding income ${row['funding_income_usd']:.2f} at {row['funding_rate']:.4%} per settlement "
                  "(predicted funding is not guaranteed)")
    checks.append(f"Break-even spread {row['break_even_spread_bps']:.1f} bps; net {row['net_expected_profit_usd']:.2f} USD "
                  f"({row['net_bps']:.1f} bps)")
    suspicious = row["net_bps"] > 500
    if suspicious:
        checks.append("WARNING: spread is unusually large — verify book freshness/validity before any action.")
    verdict = "REVIEW" if row["net_expected_profit_usd"] > 0 and not suspicious else "NO_TRADE"
    return {"symbol": req.symbol, "verdict": verdict, "scenario": row["scenario"],
            "explanation": " ".join(checks), "trace": {"opportunity": row, "input": req.model_dump()},
            "note": "AI/analysis layer cannot authorise trades; risk engine and operator decide."}


@app.websocket("/ws/scanner")
async def ws_scanner(websocket: WebSocket):
    # Equivalent gate for WebSockets (audit MEDIUM 1): browsers cannot set
    # headers on a WS handshake, so the token may arrive either as an
    # X-AAT-Token header (non-browser clients) or as the first
    # Sec-WebSocket-Protocol value (browser clients). Rejected BEFORE
    # accept in production: 4401 (bad/missing token when one is configured)
    # or 4503 (fail-closed: production with no token configured).
    presented = websocket.headers.get("x-aat-token")
    offered = [p.strip() for p in websocket.headers.get("sec-websocket-protocol", "").split(",") if p.strip()]
    if not presented and offered:
        presented = offered[0]
    if not _admin_authorized(presented):
        await websocket.close(code=4401 if settings.admin_token else 4503)
        return
    if offered:
        await websocket.accept(subprotocol=offered[0])
    else:
        await websocket.accept()
    try:
        import asyncio
        while True:
            # Blocking sync scan runs off the event loop (was nit in review).
            rows = await asyncio.to_thread(scan, ["BTCUSDT", "ETHUSDT"], 10_000.0, 1)
            await websocket.send_json({"type": "opportunities", "ts_ms": int(time.time() * 1000), "data": rows})
            await asyncio.sleep(10)
    except Exception:
        return


class BacktestRequest(BaseModel):
    bars: list[dict] = Field(description="[{ts_ms, spot_price, perp_price, funding_rate, price_kind}]")
    notional_usd: float = 10_000.0
    entry_spread_bps: float = 15.0
    exit_spread_bps: float = 2.0
    stop_loss_bps: float = -50.0
    max_holding_bars: int = 72


@app.post("/api/backtest/runs")
def backtest(req: BacktestRequest, x_aat_token: str | None = Header(default=None)):
    _check_admin(x_aat_token)
    bars = [Bar(ts_ms=b.get("ts_ms", 0), spot_price=float(b["spot_price"]), perp_price=float(b["perp_price"]),
                funding_rate=float(b.get("funding_rate", 0.0)), price_kind=b.get("price_kind", "mid"))
            for b in req.bars]
    result = run_backtest(bars, notional_usd=req.notional_usd, entry_spread_bps=req.entry_spread_bps,
                          exit_spread_bps=req.exit_spread_bps, stop_loss_bps=req.stop_loss_bps,
                          max_holding_bars=req.max_holding_bars)
    return asdict(result)
