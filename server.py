import math
import os
import sys
from datetime import datetime, timezone, timedelta
from contextlib import asynccontextmanager
from typing import Optional, Dict, Any
from fastapi import FastAPI, HTTPException, Body, Depends, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field

# Ensure current directory is on sys.path
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# Load environment variables BEFORE reading configuration or initializing components
ENV_PATH = os.path.join(BASE_DIR, ".env")
if os.path.exists(ENV_PATH):
    try:
        from dotenv import load_dotenv
        load_dotenv(ENV_PATH)
    except ImportError:
        pass

from backend.delta_client import DeltaClient
from backend.coindcx_client import CoinDCXClient
from backend.broker_balances import normalize_balances
from backend.scanner import ArbitrageScanner
from backend.portfolio import PortfolioManager
from backend.executor import ExecutionEngine
from backend.scheduler import BackgroundScheduler
from backend.bot import AutoBot
from backend.risk_manager import RiskManager
from backend.trading_mode import TradingModeManager
from backend.ledger import LedgerManager
from backend.security import (
    ALLOWED_ENV_KEYS,
    atomic_write_text,
    is_paper_only,
    parse_cors_origins,
    validate_env_value,
    verify_api_tokens,
)

# Phase 2 hard PAPER-only lock: live trading cannot be enabled via API or .env
PAPER_ONLY_LOCK = is_paper_only()

# Initialize Components
delta_key = os.environ.get("DELTA_API_KEY", "")
delta_secret = os.environ.get("DELTA_API_SECRET", "")
cdcx_key = os.environ.get("COINDCX_API_KEY", "")
cdcx_secret = os.environ.get("COINDCX_API_SECRET", "")

delta_client = DeltaClient(api_key=delta_key or None, api_secret=delta_secret or None, paper_only=PAPER_ONLY_LOCK)
coindcx_client = CoinDCXClient(api_key=cdcx_key or None, api_secret=cdcx_secret or None, paper_only=PAPER_ONLY_LOCK)
scanner = ArbitrageScanner(delta_client=delta_client, coindcx_client=coindcx_client)
ledger_manager = LedgerManager()
risk_manager = RiskManager(paper_only=PAPER_ONLY_LOCK)
portfolio = PortfolioManager(initial_balance_inr=200000.0, ledger_manager=ledger_manager, risk_manager=risk_manager)
ledger_manager.seed_from_portfolio(portfolio.data)
executor = ExecutionEngine(
    portfolio=portfolio,
    delta_client=delta_client,
    coindcx_client=coindcx_client,
    risk_manager=risk_manager,
    paper_only=PAPER_ONLY_LOCK,
)
trading_mode_manager = TradingModeManager(
    delta_client=delta_client,
    coindcx_client=coindcx_client,
    scanner=scanner,
    portfolio=portfolio,
    risk_manager=risk_manager,
    allow_live_trading=not PAPER_ONLY_LOCK,
)
executor.set_trading_mode_manager(trading_mode_manager)

scheduler = BackgroundScheduler(scanner=scanner, portfolio=portfolio, poll_interval_sec=10.0)
bot = AutoBot(
    scanner=scanner,
    executor=executor,
    portfolio=portfolio,
    trading_mode_manager=trading_mode_manager,
    risk_manager=risk_manager,
)


def require_api_auth(request: Request) -> None:
    """Protect sensitive and mutating endpoints with X-API-Token or Bearer auth."""
    x_tokens = request.headers.getlist("x-api-token")
    auth_headers = request.headers.getlist("authorization")
    if len(x_tokens) > 1 or len(auth_headers) > 1:
        raise HTTPException(
            status_code=401,
            detail="Duplicate authentication headers are not permitted.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    ok, status_code, message = verify_api_tokens(
        expected_token=os.environ.get("PUSHKAR_API_TOKEN"),
        x_api_token=x_tokens[0] if x_tokens else None,
        authorization=auth_headers[0] if auth_headers else None,
    )
    if not ok:
        headers = {"WWW-Authenticate": "Bearer"} if status_code == 401 else None
        raise HTTPException(status_code=status_code, detail=message, headers=headers)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Start background market scheduler only; AutoBot ALWAYS stays OFF on startup.
    scheduler.start()
    yield
    # Stop background workers
    bot.stop()
    scheduler.stop()


ENABLE_API_DOCS = os.environ.get("PUSHKAR_ENABLE_DOCS", "false").lower() == "true"

app = FastAPI(
    title="Pushkar Arbitrage Suite",
    description="Cross-Exchange Delta-Neutral Funding Rate Arbitrage Engine (Delta Exchange India & CoinDCX)",
    version="1.0.0",
    docs_url="/docs" if ENABLE_API_DOCS else None,
    redoc_url="/redoc" if ENABLE_API_DOCS else None,
    openapi_url="/openapi.json" if ENABLE_API_DOCS else None,
    lifespan=lifespan,
)

# Explicit CORS allow-list (wildcard '*' is disallowed)
CORS_ALLOWED_ORIGINS = parse_cors_origins(os.environ.get("CORS_ALLOWED_ORIGINS"))
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-API-Token"],
)

# Security & no-cache headers middleware
@app.middleware("http")
async def add_security_and_cache_headers(request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    path = request.url.path
    if path == "/" or path.startswith("/static") or path.startswith("/api/ledger"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response

# Request Models
class TradeRequest(BaseModel):
    asset: str
    capital_inr: float = Field(..., gt=0, description="Capital in INR, e.g. 50000 or 100000")
    leverage: int = Field(default=2, ge=1, le=2, description="Leverage multiplier (1x or 2x safety cap)")
    live_mode: bool = False

class CloseRequest(BaseModel):
    position_id: str

class AccrueRequest(BaseModel):
    position_id: str

class ConfigUpdateRequest(BaseModel):
    delta_api_key: Optional[str] = None
    delta_api_secret: Optional[str] = None
    coindcx_api_key: Optional[str] = None
    coindcx_api_secret: Optional[str] = None
    live_trading_enabled: Optional[bool] = None

class TradingModeToggleRequest(BaseModel):
    target_mode: Optional[str] = Field(default=None, description="Target trading mode: 'PAPER' or 'LIVE'")
    mode: Optional[str] = Field(default=None, description="Alias for target_mode: 'PAPER' or 'LIVE'")
    confirmation_phrase: Optional[str] = Field(default="", description="Confirmation phrase")
    user_id: Optional[str] = Field(default="web_user", description="Operator identifier for audit logging")
    reason: Optional[str] = Field(default="User toggle", description="Reason for mode change")

class CircuitBreakerResetRequest(BaseModel):
    clear_emergency_halt: bool = False

class BotToggleRequest(BaseModel):
    enabled: bool

class BotConfigRequest(BaseModel):
    min_spread_pct: Optional[float] = None
    capital_per_trade_inr: Optional[float] = None
    max_open_positions: Optional[int] = None
    leverage: Optional[int] = None
    only_top_coins: Optional[bool] = None
    entry_timing: Optional[str] = None
    auto_close_after_cycles: Optional[int] = None
    live_mode: Optional[bool] = None

# Public Liveness Endpoint
@app.get("/api/health")
def get_health():
    return {
        "status": "ok",
        "service": "Pushkar Arbitrage Suite",
        "mode": "PAPER",
        "is_live": False,
        "paper_only_lock": PAPER_ONLY_LOCK,
    }

# Auto-Bot API Endpoints (Protected)
@app.get("/api/bot/status", dependencies=[Depends(require_api_auth)])
def get_bot_status():
    return bot.get_status()

@app.post("/api/bot/toggle", dependencies=[Depends(require_api_auth)])
def toggle_bot(req: BotToggleRequest):
    if req.enabled:
        started = bot.start()
        if not started:
            raise HTTPException(
                status_code=409,
                detail="Auto-Bot cannot start while circuit breaker or emergency halt is active.",
            )
    else:
        bot.stop()
    return bot.get_status()

@app.post("/api/bot/config", dependencies=[Depends(require_api_auth)])
def update_bot_config(req: BotConfigRequest):
    if req.live_mode is True:
        raise HTTPException(
            status_code=403,
            detail={
                "success": False,
                "error_code": "PAPER_ONLY_LOCK",
                "message": "Server-side PAPER-only lock: AutoBot live_mode cannot be enabled via API.",
            },
        )
    updates = {k: v for k, v in req.model_dump().items() if v is not None}
    try:
        bot.update_config(updates)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return bot.get_status()

# Live Fee Endpoint (Real-Time Fees from Delta Exchange India & CoinDCX)
@app.get("/api/fees/live")
def get_live_fees():
    fee_map = delta_client.get_products_fee_map()
    btc_delta = fee_map.get("BTCUSD", {"maker_fee_pct": 0.02, "taker_fee_pct": 0.05})
    eth_delta = fee_map.get("ETHUSD", {"maker_fee_pct": 0.02, "taker_fee_pct": 0.05})

    return {
        "status": "online",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "timestamp_ist": datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d %H:%M:%S IST"),
        "delta_exchange_india": {
            "name": "Delta Exchange India",
            "source": "api.india.delta.exchange/v2/products (Live Stream)",
            "maker_commission_rate_pct": btc_delta.get("maker_fee_pct", 0.02),
            "taker_commission_rate_pct": btc_delta.get("taker_fee_pct", 0.05),
            "maker_order_type": "Limit / Best Bid",
            "taker_order_type": "Market Order",
            "total_products_indexed": len(fee_map)
        },
        "coindcx_futures": {
            "name": "CoinDCX Futures",
            "source": "CoinDCX Derivatives Fee Schedule",
            "maker_commission_rate_pct": 0.02,
            "taker_commission_rate_pct": 0.05,
            "maker_order_type": "Limit Order",
            "taker_order_type": "Market Order"
        },
        "pushkar_roundtrip_maker": {
            "total_entry_maker_fee_pct": 0.04,
            "total_exit_maker_fee_pct": 0.04,
            "total_roundtrip_maker_fee_pct": 0.08,
            "total_roundtrip_taker_fee_pct": 0.20,
            "maker_savings_pct": 0.12,
            "recommendation": "Use Limit Orders (Maker) to save 60% on trading fees!"
        }
    }

# API Routes
@app.get("/api/brokers/status", dependencies=[Depends(require_api_auth)])
def get_brokers_status():
    delta_health = delta_client.check_health()
    cdcx_health = coindcx_client.check_health()

    return {
        "delta": {
            "name": "Delta Exchange India",
            **delta_health,
        },
        "coindcx": {
            "name": "CoinDCX Futures",
            **cdcx_health,
        },
        "mode": trading_mode_manager.get_mode_status_text(),
        "paper_only_lock": PAPER_ONLY_LOCK,
    }

@app.get("/api/brokers/balances", dependencies=[Depends(require_api_auth)])
def get_broker_balances():
    """Fetch live account balances from both authenticated broker accounts."""
    delta = delta_client.get_wallet_balances()
    cdcx = coindcx_client.get_wallet_balances()

    delta_balances = normalize_balances(delta.get("data")) if delta.get("authenticated") else normalize_balances(None)
    cdcx_balances = normalize_balances(cdcx.get("data")) if cdcx.get("authenticated") else normalize_balances(None)

    return {
        "delta": {
            "authenticated": delta.get("authenticated", False),
            "message": delta.get("message") or delta.get("error") or (
                "No balance records returned by exchange API" if delta.get("authenticated") and not delta_balances["items"] else None
            ),
            "balances": delta_balances
        },
        "coindcx": {
            "authenticated": cdcx.get("authenticated", False),
            "message": cdcx.get("message") or cdcx.get("error") or (
                "No balance records returned by exchange API" if cdcx.get("authenticated") and not cdcx_balances["items"] else None
            ),
            "balances": cdcx_balances
        },
        "updated_at": datetime.now(timezone.utc).isoformat()
    }

@app.post("/api/brokers/test", dependencies=[Depends(require_api_auth)])
def test_broker_connection(broker: str = Body(..., embed=True)):
    import urllib.request, time, hmac, hashlib, json
    if broker == "delta":
        if not (delta_client.api_key and delta_client.api_secret):
            return {"success": False, "message": "Delta API key & secret not configured."}
        try:
            ts = str(int(time.time()))
            path = "/v2/wallet/balances"
            msg = "GET" + ts + path
            sig = hmac.new(delta_client.api_secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()
            headers = {
                "Content-Type": "application/json",
                "api-key": delta_client.api_key,
                "timestamp": ts,
                "signature": sig,
                "User-Agent": "Mozilla/5.0"
            }
            req = urllib.request.Request("https://api.india.delta.exchange" + path, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=6) as resp:
                return {"success": True, "status": "CONNECTED", "code": resp.status, "message": "Delta Exchange India authenticated successfully!"}
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            if "ip_not_whitelisted" in raw:
                return {
                    "success": False,
                    "status": "IP_RESTRICTED",
                    "message": "Delta API key is valid, but this request's source IP is not allowed. Check Delta's API error details for the source IP to whitelist.",
                }
            return {"success": False, "status": "AUTH_ERROR", "code": e.code, "message": "Delta authentication failed."}
        except Exception:
            return {"success": False, "status": "ERROR", "message": "Unable to reach Delta Exchange India."}

    elif broker == "coindcx":
        if not (coindcx_client.api_key and coindcx_client.api_secret):
            return {"success": False, "message": "CoinDCX API key & secret not configured."}
        try:
            ts = int(time.time() * 1000)
            body = json.dumps({"timestamp": ts}, separators=(',', ':'))
            sig = hmac.new(coindcx_client.api_secret.encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()
            headers = {
                "Content-Type": "application/json",
                "X-AUTH-APIKEY": coindcx_client.api_key,
                "X-AUTH-SIGNATURE": sig,
                "User-Agent": "Mozilla/5.0"
            }
            req = urllib.request.Request("https://api.coindcx.com/exchange/v1/users/info", data=body.encode("utf-8"), headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=6) as resp:
                return {"success": True, "status": "CONNECTED", "code": resp.status, "message": "CoinDCX API authenticated successfully!"}
        except urllib.error.HTTPError as e:
            return {"success": False, "status": "AUTH_ERROR", "code": e.code, "message": "CoinDCX authentication failed."}
        except Exception:
            return {"success": False, "status": "ERROR", "message": "Unable to reach CoinDCX API."}

    return {"success": False, "message": f"Unknown broker '{broker}'"}

# ==========================================
# TRADING MODE (PAPER VS LIVE) API ENDPOINTS
# ==========================================
@app.get("/api/trading/mode", dependencies=[Depends(require_api_auth)])
def get_trading_mode_status():
    """Returns current trading mode, safety verification, balances, and live position count."""
    return trading_mode_manager.get_mode_status()

@app.post("/api/trading/mode", dependencies=[Depends(require_api_auth)])
def set_trading_mode(req: TradingModeToggleRequest):
    """
    Phase 2 hard PAPER-only lock: LIVE trading cannot be enabled via API.
    """
    target = (req.target_mode or req.mode or "").upper().strip()
    if target == "LIVE":
        res = trading_mode_manager.switch_to_live(
            confirmation_phrase=req.confirmation_phrase or "",
            user_id=req.user_id or "web_user"
        )
        if not res.get("success"):
            if res.get("error_code") == "PAPER_ONLY_LOCK":
                status_code = 403
            elif res.get("error_code") == "INVALID_CONFIRMATION_PHRASE":
                status_code = 400
            else:
                status_code = 422
            raise HTTPException(status_code=status_code, detail=res)
        return res
    elif target == "PAPER":
        return trading_mode_manager.switch_to_paper(
            reason=req.reason or "User toggled mode switch to Paper Trading",
            user_id=req.user_id or "web_user"
        )
    else:
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": f"Invalid mode '{target}'. Target mode must be 'PAPER' or 'LIVE'."}
        )

@app.get("/api/trading/audit", dependencies=[Depends(require_api_auth)])
def get_trading_audit_logs():
    """Returns audit log history of all trading mode changes and live order attempts."""
    return {
        "current_mode": trading_mode_manager.get_current_mode(),
        "paper_only_lock": PAPER_ONLY_LOCK,
        "audit_logs": trading_mode_manager._audit_logs
    }

# ==========================================
# RISK MANAGEMENT & CIRCUIT BREAKER ENDPOINTS
# ==========================================
@app.get("/api/risk/status", dependencies=[Depends(require_api_auth)])
def get_risk_status():
    """Returns current risk limits, daily loss counters, and circuit breaker status."""
    return risk_manager.check_circuit_breaker()

@app.post("/api/risk/circuit-breaker/reset", dependencies=[Depends(require_api_auth)])
def reset_circuit_breaker(req: Optional[CircuitBreakerResetRequest] = Body(default=None)):
    """
    Manually resets the daily loss circuit breaker, clearing the daily loss counter.
    Emergency halt is preserved unless clear_emergency_halt=true is explicitly provided.
    """
    clear_halt = bool(req.clear_emergency_halt) if req else False
    risk_manager.reset_circuit_breaker(clear_emergency_halt=clear_halt)
    return {
        "success": True,
        "message": "Circuit breaker has been reset successfully. Daily loss counter cleared.",
        "risk_status": risk_manager.check_circuit_breaker()
    }

# ==========================================
# TRADE HISTORY LEDGER & DAILY JOURNAL APIS
# ==========================================
@app.get("/api/ledger/history", dependencies=[Depends(require_api_auth)])
def get_trade_ledger(
    mode: Optional[str] = "ALL",
    asset: Optional[str] = "ALL",
    event_type: Optional[str] = "ALL",
    date: Optional[str] = "ALL",
    limit: int = 200
):
    """Returns granular trade history ledger events with timestamps and details."""
    safe_limit = max(1, min(limit, 1000))
    events = ledger_manager.get_ledger(mode=mode, asset=asset, event_type=event_type, date=date, limit=safe_limit)
    return {
        "count": len(events),
        "events": events,
        "summary": ledger_manager.get_summary_metrics()
    }

@app.get("/api/ledger/journal", dependencies=[Depends(require_api_auth)])
def get_daily_journal():
    """Returns daily trading journal cards grouped by date with automated daily notes."""
    journal_days = ledger_manager.get_journal()
    return {
        "days_count": len(journal_days),
        "journal": journal_days,
        "summary": ledger_manager.get_summary_metrics()
    }

@app.get("/api/ledger/summary", dependencies=[Depends(require_api_auth)])
def get_ledger_summary():
    """Returns all-time performance metrics and summary statistics."""
    return ledger_manager.get_summary_metrics()

@app.get("/api/ledger/export", dependencies=[Depends(require_api_auth)])
def export_trade_ledger_csv():
    """Generates and downloads full CSV spreadsheet of the Trade History Ledger (formula-injection protected)."""
    csv_data = ledger_manager.export_csv()
    filename = f"Pushkar_Arbitrage_Trade_Ledger_{ledger_manager.get_ist_date_str()}.csv"
    return Response(
        content=csv_data,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
        }
    )

@app.get("/api/ledger/receipt/{position_id}", dependencies=[Depends(require_api_auth)])
def get_trade_receipt(position_id: str):
    """Returns detailed trade receipt for modal inspection."""
    events = [e for e in ledger_manager.ledger if e.get("position_id") == position_id]
    if not events:
        raise HTTPException(status_code=404, detail="Trade record not found in ledger")
    return {"position_id": position_id, "events": events}

@app.delete("/api/ledger/journal/{date_str}", dependencies=[Depends(require_api_auth)])
def delete_journal_day(date_str: str):
    """Deletes daily journal and ledger events for a specific date (e.g. 2026-11-29)."""
    removed = ledger_manager.remove_journal_date(date_str)
    return {
        "success": True,
        "removed": removed,
        "message": f"Daily journal and ledger records for {date_str} removed.",
        "summary": ledger_manager.get_summary_metrics()
    }

@app.get("/api/status")
def get_system_status():
    curr_mode = trading_mode_manager.get_current_mode()
    is_live = (curr_mode == "LIVE")
    delta_health = delta_client.check_health()
    cdcx_health = coindcx_client.check_health()
    return {
        "status": "online",
        "service": "Pushkar Arbitrage Suite",
        "version": "1.0.0",
        "mode": curr_mode,
        "is_live": is_live,
        "paper_only_lock": PAPER_ONLY_LOCK,
        "status_label": "LIVE TRADING — REAL MONEY" if is_live else "PAPER TRADING — SIMULATION ONLY",
        "delta_india_connected": delta_health["connected"],
        "coindcx_connected": cdcx_health["connected"],
    }

@app.get("/api/scanner/countdown")
def get_countdown():
    return scanner.get_funding_countdown()

@app.get("/api/scanner/summary")
def get_summary():
    return scanner.get_summary_stats()

@app.get("/api/scanner/opportunities")
def get_opportunities(min_spread: float = 0.05):
    opps = scanner.scan_opportunities(min_spread_pct=min_spread)
    return {
        "count": len(opps),
        "min_spread_filter_pct": min_spread,
        "opportunities": opps
    }

@app.get("/api/portfolio", dependencies=[Depends(require_api_auth)])
def get_portfolio(mode: Optional[str] = None):
    summary = portfolio.get_summary(mode=mode)
    positions = [p for p in portfolio.data.get("positions", []) if p.get("status") == "OPEN"]
    if mode:
        positions = [p for p in positions if p.get("mode", "PAPER") == mode.upper()]
    history = portfolio.data.get("history", [])
    if mode:
        history = [h for h in history if h.get("mode", "PAPER") == mode.upper()]
    return {
        "summary": summary,
        "open_positions": positions,
        "history": history
    }

@app.post("/api/portfolio/reset", dependencies=[Depends(require_api_auth)])
def reset_portfolio(balance_inr: float = 200000.0):
    if not math.isfinite(balance_inr) or balance_inr <= 0 or balance_inr > 100_000_000.0:
        raise HTTPException(
            status_code=400,
            detail="balance_inr must be a finite number between 0 and 100,000,000."
        )
    portfolio.reset(balance_inr=balance_inr)
    return {"success": True, "message": f"Portfolio reset with ₹{balance_inr:,.0f} INR."}

@app.post("/api/trade/execute", dependencies=[Depends(require_api_auth)])
def execute_trade(req: TradeRequest):
    if req.live_mode:
        raise HTTPException(
            status_code=403,
            detail={
                "success": False,
                "error_code": "PAPER_ONLY_LOCK",
                "message": "Server-side PAPER-only lock: live trades cannot be executed via API.",
            },
        )

    # Find opportunity details
    opps = scanner.scan_opportunities(min_spread_pct=0.01)
    target_opp = next((o for o in opps if o["asset"].upper() == req.asset.upper()), None)

    if not target_opp:
        raise HTTPException(
            status_code=404,
            detail=f"Arbitrage pair for asset '{req.asset}' not currently available or below spread threshold."
        )

    res = executor.execute_arbitrage(
        asset=req.asset.upper(),
        capital_inr=req.capital_inr,
        leverage=req.leverage,
        opportunity=target_opp,
        live_override=False
    )

    if not res.get("success"):
        status_code = 403 if res.get("error_code") == "PAPER_ONLY_LOCK" else 400
        raise HTTPException(status_code=status_code, detail=res.get("message", "Trade failed"))

    return res

@app.post("/api/trade/close", dependencies=[Depends(require_api_auth)])
def close_trade(req: CloseRequest):
    res = portfolio.close_position(req.position_id)
    if not res.get("success"):
        raise HTTPException(status_code=404, detail=res.get("message", "Position not found"))
    return res

@app.post("/api/trade/accrue-funding", dependencies=[Depends(require_api_auth)])
def accrue_funding(req: AccrueRequest):
    res = portfolio.simulate_funding_accrual(req.position_id)
    if not res.get("success"):
        raise HTTPException(status_code=404, detail=res.get("message", "Position not found"))
    return res

@app.get("/api/config", dependencies=[Depends(require_api_auth)])
def get_config():
    return {
        "live_trading_enabled": False,
        "paper_only_lock": PAPER_ONLY_LOCK,
        "trading_mode": trading_mode_manager.get_current_mode(),
        "delta_api_key_set": bool(delta_client.api_key),
        "coindcx_api_key_set": bool(coindcx_client.api_key)
    }

@app.post("/api/config", dependencies=[Depends(require_api_auth)])
def update_config(req: ConfigUpdateRequest):
    if req.live_trading_enabled is True:
        raise HTTPException(
            status_code=403,
            detail={
                "success": False,
                "error_code": "PAPER_ONLY_LOCK",
                "message": "LIVE trading cannot be enabled via API; system is locked to PAPER-only mode.",
            },
        )

    # Validate all string fields against newline/control-character injection before touching disk
    field_values = {
        "DELTA_API_KEY": req.delta_api_key,
        "DELTA_API_SECRET": req.delta_api_secret,
        "COINDCX_API_KEY": req.coindcx_api_key,
        "COINDCX_API_SECRET": req.coindcx_api_secret,
    }
    try:
        for env_key, val in field_values.items():
            validate_env_value(env_key, val)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    lines = []
    if os.path.exists(ENV_PATH):
        with open(ENV_PATH, "r", encoding="utf-8") as f:
            lines = f.readlines()

    env_map: Dict[str, str] = {}
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            key = k.strip()
            val = v.strip()
            if key in ALLOWED_ENV_KEYS:
                env_map[key] = val

    if req.delta_api_key is not None:
        env_map["DELTA_API_KEY"] = req.delta_api_key
        delta_client.api_key = req.delta_api_key or None
    if req.delta_api_secret is not None:
        env_map["DELTA_API_SECRET"] = req.delta_api_secret
        delta_client.api_secret = req.delta_api_secret or None
    if req.coindcx_api_key is not None:
        env_map["COINDCX_API_KEY"] = req.coindcx_api_key
        coindcx_client.api_key = req.coindcx_api_key or None
    if req.coindcx_api_secret is not None:
        env_map["COINDCX_API_SECRET"] = req.coindcx_api_secret
        coindcx_client.api_secret = req.coindcx_api_secret or None
    # Always persist LIVE_TRADING_ENABLED=false while hard PAPER-only lock is active
    if req.live_trading_enabled is not None:
        env_map["LIVE_TRADING_ENABLED"] = "false"

    # Double-check every serialized key/value before atomic write
    rendered_lines = []
    for k, v in env_map.items():
        if k not in ALLOWED_ENV_KEYS:
            continue
        validate_env_value(k, v)
        rendered_lines.append(f"{k}={v}\n")

    atomic_write_text(ENV_PATH, "".join(rendered_lines), mode=0o600)

    return {"success": True, "message": "Settings updated successfully."}

# Mount static frontend
frontend_dir = os.path.join(BASE_DIR, "frontend")
if os.path.exists(frontend_dir):
    app.mount("/static", StaticFiles(directory=frontend_dir), name="static")

@app.get("/")
def serve_index():
    index_file = os.path.join(frontend_dir, "index.html")
    if os.path.exists(index_file):
        response = FileResponse(index_file)
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response
    return {"message": "Pushkar Arbitrage API is running. Place index.html inside frontend/"}

if __name__ == "__main__":
    import uvicorn
    PORT = int(os.environ.get("PORT", 8888))
    HOST = os.environ.get("HOST", "127.0.0.1")

    print("\n" + "=" * 60)
    print("  PUSHKAR ARBITRAGE TRADING PLATFORM (PAPER-ONLY LOCKED)")
    print(f"  Bind Address     : http://{HOST}:{PORT}")
    print("  API Docs         :", "ENABLED" if ENABLE_API_DOCS else "DISABLED")
    print("=" * 60 + "\n")
    uvicorn.run(app, host=HOST, port=PORT)
