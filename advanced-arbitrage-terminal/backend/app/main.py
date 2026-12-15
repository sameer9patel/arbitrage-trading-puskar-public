"""AAT API — PAPER trading only. Live execution is disabled in this build.

Run (local dev):  uvicorn app.main:app --port 18101
Exchange secrets are never accepted by, stored in, or returned from this API
in this build. Mutating endpoints require X-AAT-Token when AAT_ADMIN_TOKEN is set.
"""
from __future__ import annotations

import time
from dataclasses import asdict

from fastapi import FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from .backtest import Bar, run_backtest
from .calculations import CostAssumptions, FeeSchedule, evaluate
from .config import settings
from .exchange_adapters import BinancePublicAdapter, allow_short_spot
from .oms import OMS
from .paper import PaperAccount
from .risk import RiskLimits, RiskState

app = FastAPI(title="Advanced Arbitrage Terminal", version="0.1.0")
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:18102", "http://127.0.0.1:18102"],
                   allow_methods=["GET", "POST"], allow_headers=["*"])

account = PaperAccount(balance_usd=100_000.0)
oms = OMS(account)
risk = RiskState()
adapter = BinancePublicAdapter()
_started = time.time()


def _check_admin(token: str | None) -> None:
    if settings.admin_token and token != settings.admin_token:
        raise HTTPException(status_code=401, detail="Valid X-AAT-Token required for mutating endpoints")


def scan(symbols: list[str], notional_usd: float, settlements: int) -> list[dict]:
    out = []
    for symbol in symbols:
        try:
            spot = adapter.fetch_book(symbol, "spot")
            perp = adapter.fetch_book(symbol, "perp")
            funding = adapter.fetch_funding(symbol)
        except Exception as exc:  # stale/unavailable feed is reported, never faked
            out.append({"symbol": symbol, "error": f"Market data unavailable: {type(exc).__name__}"})
            continue
        opp = evaluate(symbol, spot, perp, notional_usd=notional_usd,
                       funding_rate=funding.rate, settlements_held=settlements,
                       allow_short_spot=allow_short_spot(adapter.name))
        if opp is None:
            out.append({"symbol": symbol, "error": "Insufficient/crossed book depth"})
        else:
            d = asdict(opp)
            d["funding_next_settlement_ms"] = funding.next_settlement_ms
            d["feed_ts_ms"] = max(spot.ts_ms, perp.ts_ms) or int(time.time() * 1000)
            out.append(d)
    out.sort(key=lambda r: r.get("score", -1), reverse=True)
    return out


@app.get("/health")
def health():
    return {"status": "ok", "mode": "PAPER", "live_trading_enabled": False,
            "service": "advanced-arbitrage-terminal", "uptime_s": round(time.time() - _started, 1)}


@app.get("/api/system/health")
def system_health():
    return {"status": "ok", "mode": settings.trading_mode, "kill_switch": risk.kill_switch,
            "circuit_breaker_tripped": risk.daily_loss_circuit_breaker_tripped,
            "realized_pnl_today_usd": risk.realized_pnl_today_usd,
            "open_positions": risk.open_positions, "allocated_capital_usd": risk.allocated_capital_usd,
            "limits": asdict(risk.limits), "database_url_scheme": settings.database_url.split(":")[0],
            "redis_configured": bool(settings.redis_url)}


@app.get("/api/opportunities")
def opportunities(symbols: str = "BTCUSDT,ETHUSDT", notional_usd: float = 10_000.0, settlements: int = 1):
    syms = [s.strip().upper() for s in symbols.split(",") if s.strip()][:20]
    return {"mode": "PAPER", "generated_at_ms": int(time.time() * 1000),
            "opportunities": scan(syms, notional_usd, settlements),
            "note": "Ranking is informational. Execution requires risk checks and fresh book depth."}


class PairRequest(BaseModel):
    client_order_id: str
    symbol: str = "BTCUSDT"
    notional_usd: float = 10_000.0
    scenario: str = "A_LONG_SPOT_SHORT_PERP"


@app.post("/api/paper/orders/pair")
def paper_pair(req: PairRequest, x_aat_token: str | None = Header(default=None)):
    _check_admin(x_aat_token)
    settings.require_paper()
    try:
        spot = adapter.fetch_book(req.symbol, "spot")
        perp = adapter.fetch_book(req.symbol, "perp")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Market data unavailable: {type(exc).__name__}")
    qty = req.notional_usd / ((spot.best_bid + perp.best_bid) / 2 or req.notional_usd)
    depth_usd = min(sum(l.price * l.qty for l in spot.bids), sum(l.price * l.qty for l in perp.bids))
    ok, reasons = risk.check_new_trade(notional_usd=req.notional_usd, book_depth_usd=depth_usd, slippage_bps=2.0)
    if not ok:
        raise HTTPException(status_code=403, detail={"risk_blocked": reasons})
    pair = oms.execute_pair(client_order_id=req.client_order_id, symbol=req.symbol,
                            scenario=req.scenario, qty=qty, spot_book=spot, perp_book=perp,
                            now_ms=int(time.time() * 1000))
    if pair.state == "COMPLETE" and pair.position:
        risk.open_positions += 1
        risk.allocated_capital_usd += req.notional_usd
    return {"pair_id": pair.pair_id, "state": pair.state, "notes": pair.notes,
            "leg1": asdict(pair.leg1) if pair.leg1 else None, "leg2": asdict(pair.leg2) if pair.leg2 else None}


@app.get("/api/paper/portfolio")
def paper_portfolio():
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
    await websocket.accept()
    try:
        import asyncio
        while True:
            rows = scan(["BTCUSDT", "ETHUSDT"], 10_000.0, 1)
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
