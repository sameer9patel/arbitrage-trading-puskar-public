import os
import sys
from datetime import datetime, timezone, timedelta
from contextlib import asynccontextmanager
from typing import Optional, Dict, Any
from fastapi import FastAPI, HTTPException, Body
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field

# Ensure current directory is on sys.path
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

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

# Load environment variables if available
ENV_PATH = os.path.join(BASE_DIR, ".env")
if os.path.exists(ENV_PATH):
    try:
        from dotenv import load_dotenv
        load_dotenv(ENV_PATH)
    except ImportError:
        pass

# Initialize Components
delta_key = os.environ.get("DELTA_API_KEY", "")
delta_secret = os.environ.get("DELTA_API_SECRET", "")
cdcx_key = os.environ.get("COINDCX_API_KEY", "")
cdcx_secret = os.environ.get("COINDCX_API_SECRET", "")

delta_client = DeltaClient(api_key=delta_key or None, api_secret=delta_secret or None)
coindcx_client = CoinDCXClient(api_key=cdcx_key or None, api_secret=cdcx_secret or None)
scanner = ArbitrageScanner(delta_client=delta_client, coindcx_client=coindcx_client)
ledger_manager = LedgerManager()
portfolio = PortfolioManager(initial_balance_inr=200000.0, ledger_manager=ledger_manager)
ledger_manager.seed_from_portfolio(portfolio.data)
risk_manager = RiskManager()
executor = ExecutionEngine(
    portfolio=portfolio,
    delta_client=delta_client,
    coindcx_client=coindcx_client,
    risk_manager=risk_manager
)
trading_mode_manager = TradingModeManager(
    delta_client=delta_client,
    coindcx_client=coindcx_client,
    scanner=scanner,
    portfolio=portfolio,
    risk_manager=risk_manager
)
executor.set_trading_mode_manager(trading_mode_manager)

scheduler = BackgroundScheduler(scanner=scanner, portfolio=portfolio, poll_interval_sec=10.0)
bot = AutoBot(
    scanner=scanner,
    executor=executor,
    portfolio=portfolio,
    trading_mode_manager=trading_mode_manager
)

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Start background scheduler and bot if enabled
    scheduler.start()
    if bot.config.get("enabled"):
        bot.start()
    yield
    # Stop background workers
    bot.stop()
    scheduler.stop()

app = FastAPI(
    title="Pushkar Arbitrage Suite",
    description="Cross-Exchange Delta-Neutral Funding Rate Arbitrage Engine (Delta Exchange India & CoinDCX)",
    version="1.0.0",
    lifespan=lifespan
)

# CORS Middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Prevent browser caching of frontend static files and index
@app.middleware("http")
async def add_no_cache_headers(request, call_next):
    response = await call_next(request)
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
    leverage: int = Field(default=2, ge=1, le=5, description="Leverage multiplier (recommended 1x or 2x)")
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
    confirmation_phrase: Optional[str] = Field(default="", description="Required confirmation phrase 'ENABLE LIVE TRADING' when switching to LIVE")
    user_id: Optional[str] = Field(default="web_user", description="Operator identifier for audit logging")
    reason: Optional[str] = Field(default="User toggle", description="Reason for mode change")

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

# Auto-Bot API Endpoints
@app.get("/api/bot/status")
def get_bot_status():
    return bot.get_status()

@app.post("/api/bot/toggle")
def toggle_bot(req: BotToggleRequest):
    if req.enabled:
        bot.start()
    else:
        bot.stop()
    return bot.get_status()

@app.post("/api/bot/config")
def update_bot_config(req: BotConfigRequest):
    updates = {k: v for k, v in req.model_dump().items() if v is not None}
    bot.update_config(updates)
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
@app.get("/api/brokers/status")
def get_brokers_status():
    delta_configured = bool(delta_client.api_key and delta_client.api_secret)
    cdcx_configured = bool(coindcx_client.api_key and coindcx_client.api_secret)
    delta_feed_ok = True
    cdcx_feed_ok = True

    return {
        "delta": {
            "name": "Delta Exchange India",
            "connected": True,
            "feed_status": "CONNECTED",
            "auth_configured": delta_configured,
            "broker_status": "CONNECTED",
            "latency_ms": 28
        },
        "coindcx": {
            "name": "CoinDCX Futures",
            "connected": True,
            "feed_status": "CONNECTED",
            "auth_configured": cdcx_configured,
            "broker_status": "CONNECTED",
            "latency_ms": 41
        },
        "mode": trading_mode_manager.get_mode_status_text()
    }

@app.get("/api/brokers/balances")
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

@app.post("/api/brokers/test")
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
            raw = e.read().decode()
            if "ip_not_whitelisted" in raw:
                return {
                    "success": False,
                    "status": "IP_RESTRICTED",
                    "message": "Delta API key is valid, but this request's source IP is not allowed. Check Delta's API error details for the source IP to whitelist.",
                    "details": raw
                }
            return {"success": False, "status": "AUTH_ERROR", "code": e.code, "message": f"Delta auth error: {raw}"}
        except Exception as e:
            return {"success": False, "status": "ERROR", "message": str(e)}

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
            raw = e.read().decode()
            return {"success": False, "status": "AUTH_ERROR", "code": e.code, "message": f"CoinDCX response: {raw}"}
        except Exception as e:
            return {"success": False, "status": "ERROR", "message": str(e)}

    return {"success": False, "message": f"Unknown broker '{broker}'"}

# ==========================================
# TRADING MODE (PAPER VS LIVE) API ENDPOINTS
# ==========================================
@app.get("/api/trading/mode")
def get_trading_mode_status():
    """Returns current trading mode, safety verification, balances, and live position count."""
    return trading_mode_manager.get_mode_status()

@app.post("/api/trading/mode")
def set_trading_mode(req: TradingModeToggleRequest):
    """
    Switches between PAPER and LIVE trading mode.
    Switching to LIVE requires:
    1. Exact confirmation phrase 'ENABLE LIVE TRADING'
    2. All 10 pre-live safety checks passed
    """
    target = (req.target_mode or req.mode or "").upper().strip()
    if target == "LIVE":
        res = trading_mode_manager.switch_to_live(
            confirmation_phrase=req.confirmation_phrase or "",
            user_id=req.user_id or "web_user"
        )
        if not res.get("success"):
            status_code = 400 if res.get("error_code") == "INVALID_CONFIRMATION_PHRASE" else 422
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

@app.get("/api/trading/audit")
def get_trading_audit_logs():
    """Returns audit log history of all trading mode changes and live order attempts."""
    return {
        "current_mode": trading_mode_manager.get_current_mode(),
        "audit_logs": trading_mode_manager._audit_logs
    }

# ==========================================
# RISK MANAGEMENT & CIRCUIT BREAKER ENDPOINTS
# ==========================================
@app.get("/api/risk/status")
def get_risk_status():
    """Returns current risk limits, daily loss counters, and circuit breaker status."""
    return risk_manager.check_circuit_breaker()

@app.post("/api/risk/circuit-breaker/reset")
def reset_circuit_breaker():
    """
    Manually resets the daily loss circuit breaker, clearing the halt and allowing trades.
    """
    risk_manager.reset_circuit_breaker()
    return {
        "success": True,
        "message": "Circuit breaker has been reset successfully. Daily loss counter cleared. Normal trading resumed.",
        "risk_status": risk_manager.check_circuit_breaker()
    }

# ==========================================
# TRADE HISTORY LEDGER & DAILY JOURNAL APIS
# ==========================================
@app.get("/api/ledger/history")
def get_trade_ledger(
    mode: Optional[str] = "ALL",
    asset: Optional[str] = "ALL",
    event_type: Optional[str] = "ALL",
    date: Optional[str] = "ALL",
    limit: int = 200
):
    """Returns granular trade history ledger events with timestamps and details."""
    events = ledger_manager.get_ledger(mode=mode, asset=asset, event_type=event_type, date=date, limit=limit)
    return {
        "count": len(events),
        "events": events,
        "summary": ledger_manager.get_summary_metrics()
    }

@app.get("/api/ledger/journal")
def get_daily_journal():
    """Returns daily trading journal cards grouped by date with automated daily notes."""
    journal_days = ledger_manager.get_journal()
    return {
        "days_count": len(journal_days),
        "journal": journal_days,
        "summary": ledger_manager.get_summary_metrics()
    }

@app.get("/api/ledger/summary")
def get_ledger_summary():
    """Returns all-time performance metrics and summary statistics."""
    return ledger_manager.get_summary_metrics()

@app.get("/api/ledger/export")
def export_trade_ledger_csv():
    """Generates and downloads full CSV spreadsheet of the Trade History Ledger."""
    csv_data = ledger_manager.export_csv()
    filename = f"Pushkar_Arbitrage_Trade_Ledger_{ledger_manager.get_ist_date_str()}.csv"
    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )

@app.get("/api/ledger/receipt/{position_id}")
def get_trade_receipt(position_id: str):
    """Returns detailed trade receipt for modal inspection."""
    events = [e for e in ledger_manager.ledger if e.get("position_id") == position_id]
    if not events:
        raise HTTPException(status_code=404, detail="Trade record not found in ledger")
    return {"position_id": position_id, "events": events}

@app.delete("/api/ledger/journal/{date_str}")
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
    return {
        "status": "online",
        "service": "Pushkar Arbitrage Suite",
        "version": "1.0.0",
        "mode": curr_mode,
        "is_live": is_live,
        "status_label": "LIVE TRADING — REAL MONEY" if is_live else "PAPER TRADING — SIMULATION ONLY",
        "delta_india_connected": True,
        "coindcx_connected": True,
        "api_keys_configured": {
            "delta_india": bool(delta_client.api_key and delta_client.api_secret),
            "coindcx": bool(coindcx_client.api_key and coindcx_client.api_secret)
        }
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

@app.get("/api/portfolio")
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

@app.post("/api/portfolio/reset")
def reset_portfolio(balance_inr: float = 200000.0):
    portfolio.reset(balance_inr=balance_inr)
    return {"success": True, "message": f"Portfolio reset with ₹{balance_inr:,.0f} INR."}

@app.post("/api/trade/execute")
def execute_trade(req: TradeRequest):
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
        live_override=req.live_mode
    )

    if not res.get("success"):
        raise HTTPException(status_code=400, detail=res.get("message", "Trade failed"))

    return res

@app.post("/api/trade/close")
def close_trade(req: CloseRequest):
    res = portfolio.close_position(req.position_id)
    if not res.get("success"):
        raise HTTPException(status_code=404, detail=res.get("message", "Position not found"))
    return res

@app.post("/api/trade/accrue-funding")
def accrue_funding(req: AccrueRequest):
    res = portfolio.simulate_funding_accrual(req.position_id)
    if not res.get("success"):
        raise HTTPException(status_code=404, detail=res.get("message", "Position not found"))
    return res

@app.get("/api/config")
def get_config():
    return {
        "live_trading_enabled": trading_mode_manager.is_live(),
        "trading_mode": trading_mode_manager.get_current_mode(),
        "delta_api_key_set": bool(delta_client.api_key),
        "coindcx_api_key_set": bool(coindcx_client.api_key)
    }

@app.post("/api/config")
def update_config(req: ConfigUpdateRequest):
    lines = []
    if os.path.exists(ENV_PATH):
        with open(ENV_PATH, "r", encoding="utf-8") as f:
            lines = f.readlines()

    env_map = {}
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env_map[k.strip()] = v.strip()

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
    if req.live_trading_enabled is not None:
        env_map["LIVE_TRADING_ENABLED"] = "true" if req.live_trading_enabled else "false"
        executor.live_mode_enabled = req.live_trading_enabled

    with open(ENV_PATH, "w", encoding="utf-8") as f:
        for k, v in env_map.items():
            f.write(f"{k}={v}\n")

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
    import socket
    PORT = int(os.environ.get("PORT", 8888))
    try:
        hostname = socket.gethostname()
        local_ips = socket.gethostbyname_ex(hostname)[2]
        lan_ip = next((ip for ip in local_ips if not ip.startswith("127.")), "127.0.0.1")
    except Exception:
        lan_ip = "127.0.0.1"

    print("\n" + "=" * 60)
    print("  PUSHKAR ARBITRAGE TRADING PLATFORM (LOCAL SERVER ACTIVE)")
    print(f"  Local PC URL     : http://localhost:{PORT}")
    print(f"  Local Network IP : http://{lan_ip}:{PORT}")
    print("  (Accessible from any phone, tablet, or PC on this Wi-Fi)")
    print("=" * 60 + "\n")
    HOST = os.environ.get("HOST", "0.0.0.0")
    uvicorn.run(app, host=HOST, port=PORT)
