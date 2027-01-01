import logging
import math
import time
import os
import json
import threading
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Any, Optional

from .security import atomic_write_json

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")
BOT_CONFIG_FILE = os.path.join(DATA_DIR, "bot_config.json")
BOT_LOGS_FILE = os.path.join(DATA_DIR, "bot_logs.json")

_VALID_ENTRY_TIMINGS = ("window_only", "immediate")

class AutoBot:
    """
    Automated Arbitrage Trading Bot.
    Scans for optimal funding rate spreads between Delta Exchange India and CoinDCX,
    and executes delta-neutral market-hedged trades automatically according to risk rules.
    Defaults strictly to OFF and PAPER-only on every startup.
    """
    def __init__(self, scanner, executor, portfolio, trading_mode_manager=None, risk_manager=None, config_file: Optional[str] = None, logs_file: Optional[str] = None):
        self.scanner = scanner
        self.executor = executor
        self.portfolio = portfolio
        self.trading_mode_manager = trading_mode_manager
        self.risk_manager = risk_manager or getattr(executor, "risk_manager", None)
        self.config_file = config_file or BOT_CONFIG_FILE
        self.logs_file = logs_file or BOT_LOGS_FILE

        os.makedirs(os.path.dirname(self.config_file), exist_ok=True)
        os.makedirs(os.path.dirname(self.logs_file), exist_ok=True)
        self.config = self._load_config()
        self.logs: List[Dict[str, Any]] = self._load_logs()

        self.running = False
        self.thread: Optional[threading.Thread] = None
        self.lock = threading.RLock()
        self.stats = {
            "total_trades_opened": 0,
            "total_funding_captured_inr": 0.0,
            "last_scan_time": None,
            "last_action": "Bot initialized (OFF by default)"
        }

    def set_trading_mode_manager(self, manager):
        self.trading_mode_manager = manager

    def _load_config(self) -> Dict[str, Any]:
        default_config = {
            "enabled": False,
            "min_spread_pct": 0.30,          # Minimum 8h spread % to trigger trade
            "capital_per_trade_inr": 25000.0, # Margin allocated per trade (split 50/50 between exchanges)
            "max_open_positions": 3,          # Maximum concurrent hedged positions
            "leverage": 2,                    # 1x or 2x
            "only_top_coins": False,          # Restrict to major coins only
            "entry_timing": "window_only",    # "window_only" (15-30m before snapshot) or "immediate"
            "auto_close_after_cycles": 1,     # Close after N cycles, or 0 to hold
            "live_mode": False                # Always locked False in PAPER-only mode
        }
        if os.path.exists(self.config_file):
            try:
                with open(self.config_file, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                    if isinstance(saved, dict):
                        for k in default_config:
                            if k in saved:
                                default_config[k] = saved[k]
            except Exception as e:
                logger.warning("Failed to load bot config: %s", e)
        # Safety invariants: ALWAYS boot OFF and PAPER-only
        default_config["enabled"] = False
        default_config["live_mode"] = False
        return default_config

    def _save_config(self):
        try:
            atomic_write_json(self.config_file, self.config, indent=2)
        except Exception as e:
            logger.warning("Failed to save bot config: %s", e)

    def _load_logs(self) -> List[Dict[str, Any]]:
        if os.path.exists(self.logs_file):
            try:
                with open(self.logs_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return data[-100:] if isinstance(data, list) else []
            except Exception as e:
                logger.warning("Failed to load bot logs: %s", e)
        return []

    def _log(self, level: str, message: str, details: Optional[Dict[str, Any]] = None):
        entry = {
            "time": datetime.now(IST).strftime("%H:%M:%S"),
            "date": datetime.now(IST).strftime("%Y-%m-%d"),
            "level": level,  # INFO, SUCCESS, WARNING, ACTION
            "message": message,
            "details": details or {}
        }
        with self.lock:
            self.logs.append(entry)
            if len(self.logs) > 200:
                self.logs = self.logs[-200:]
            try:
                atomic_write_json(self.logs_file, self.logs, indent=2)
            except Exception as e:
                logger.warning("Failed to save bot logs: %s", e)
            self.stats["last_action"] = message

    def _is_risk_halted(self) -> Optional[str]:
        if not self.risk_manager:
            return None
        cb = self.risk_manager.check_circuit_breaker()
        if cb.get("emergency_halt"):
            return "Emergency Trading Halt is active."
        if cb.get("circuit_breaker_triggered"):
            return f"Circuit breaker active: {cb.get('circuit_breaker_reason')}"
        return None

    def update_config(self, new_settings: Dict[str, Any]) -> Dict[str, Any]:
        with self.lock:
            if new_settings.get("live_mode") is True:
                raise ValueError("Server-side PAPER-only lock: AutoBot live_mode cannot be enabled.")

            if "leverage" in new_settings:
                lev = new_settings["leverage"]
                if isinstance(lev, bool) or not isinstance(lev, int) or lev < 1 or lev > 2:
                    raise ValueError("Bot leverage must be an integer between 1 and 2.")
            if "min_spread_pct" in new_settings:
                sp = new_settings["min_spread_pct"]
                if isinstance(sp, bool) or not isinstance(sp, (int, float)) or not math.isfinite(sp) or sp < 0:
                    raise ValueError("min_spread_pct must be a non-negative finite number.")
            if "capital_per_trade_inr" in new_settings:
                cap = new_settings["capital_per_trade_inr"]
                if isinstance(cap, bool) or not isinstance(cap, (int, float)) or not math.isfinite(cap) or cap < 1000.0:
                    raise ValueError("capital_per_trade_inr must be a finite number >= 1000.")
            if "max_open_positions" in new_settings:
                mp = new_settings["max_open_positions"]
                if isinstance(mp, bool) or not isinstance(mp, int) or mp < 1 or mp > 10:
                    raise ValueError("max_open_positions must be an integer between 1 and 10.")
            if "auto_close_after_cycles" in new_settings:
                ac = new_settings["auto_close_after_cycles"]
                if isinstance(ac, bool) or not isinstance(ac, int) or ac < 0:
                    raise ValueError("auto_close_after_cycles must be a non-negative integer.")
            if "entry_timing" in new_settings and new_settings["entry_timing"] not in _VALID_ENTRY_TIMINGS:
                raise ValueError(f"entry_timing must be one of {_VALID_ENTRY_TIMINGS}.")

            for k, v in new_settings.items():
                if k == "enabled":
                    # Use start()/stop() to control running state
                    continue
                if k in self.config:
                    self.config[k] = v
            self.config["live_mode"] = False
            self._save_config()
            self._log("INFO", f"Bot configuration updated: {list(new_settings.keys())}")
        return self.config

    def start(self) -> bool:
        with self.lock:
            halt_reason = self._is_risk_halted()
            if halt_reason:
                self.running = False
                self.config["enabled"] = False
                self._save_config()
                self._log("WARNING", f"Auto-Bot refused to start: {halt_reason}")
                return False
            if self.running:
                return True
            self.running = True
            self.config["enabled"] = True
            self.config["live_mode"] = False
            self._save_config()
            self._log("SUCCESS", "Auto-Bot started in PAPER mode! Scanning markets in real-time...")
            self.thread = threading.Thread(target=self._run_bot_loop, daemon=True)
            self.thread.start()
            return True

    def stop(self):
        with self.lock:
            self.running = False
            self.config["enabled"] = False
            self._save_config()
            self._log("WARNING", "Auto-Bot paused by user.")

    def get_status(self) -> Dict[str, Any]:
        with self.lock:
            open_pos = [p for p in self.portfolio.data.get("positions", []) if p.get("status") == "OPEN"]
            system_mode = self.trading_mode_manager.get_current_mode() if self.trading_mode_manager else "PAPER"
            return {
                "running": self.running,
                "current_mode": system_mode,
                "is_live": (system_mode == "LIVE"),
                "paper_only_lock": True,
                "config": dict(self.config),
                "stats": {
                    **self.stats,
                    "active_positions_count": len(open_pos),
                    "available_cash_inr": self.portfolio.data.get("balance_inr", 0.0)
                },
                "recent_logs": self.logs[-25:]
            }

    def _run_bot_loop(self):
        """Core background loop of the Auto-Bot."""
        while self.running:
            try:
                self._bot_tick()
            except Exception as e:
                self._log("WARNING", f"Bot loop cycle warning: {e}")
            time.sleep(12.0)  # Check market every 12 seconds

    def _bot_tick(self):
        now_str = datetime.now(IST).strftime("%H:%M:%S")
        self.stats["last_scan_time"] = now_str

        # 0. Stop opening trades if circuit breaker or emergency halt is active
        halt_reason = self._is_risk_halted()
        if halt_reason:
            self._log("WARNING", f"Auto-Bot paused trading cycle: {halt_reason}")
            return

        # 1. Check countdown & timing window
        countdown = self.scanner.get_funding_countdown()
        is_window = countdown["is_entry_window"]

        # If timing setting is "window_only", only open trades 5-30m before payout snapshot
        if self.config.get("entry_timing") == "window_only" and not is_window:
            # Still check existing positions for auto-take-profit or cycle completion
            self._manage_active_positions(countdown)
            return

        # 2. Check position capacity
        open_pos = [p for p in self.portfolio.data.get("positions", []) if p.get("status") == "OPEN"]
        max_pos = int(self.config.get("max_open_positions", 3))
        if len(open_pos) >= max_pos:
            self._manage_active_positions(countdown)
            return

        # 3. Check cash balance
        capital = float(self.config.get("capital_per_trade_inr", 25000.0))
        avail_cash = float(self.portfolio.data.get("balance_inr", 0.0))
        if avail_cash < capital:
            return

        # 4. Scan opportunities
        min_spread = float(self.config.get("min_spread_pct", 0.30))
        opps = self.scanner.scan_opportunities(min_spread_pct=min_spread)

        # Filter by Top Coins if requested
        if self.config.get("only_top_coins"):
            opps = [o for o in opps if o.get("is_major")]

        # Filter out already open assets
        open_assets = {p["asset"].upper() for p in open_pos}
        candidates = [o for o in opps if o["asset"].upper() not in open_assets]

        if not candidates:
            self._manage_active_positions(countdown)
            return

        # Select highest spread candidate with valid safety rating
        best_candidate = None
        for cand in candidates:
            # Exclude extreme price divergence unless high volume
            if cand.get("price_diff_pct", 0) > 3.5:
                continue
            best_candidate = cand
            break

        if not best_candidate:
            best_candidate = candidates[0]

        # 5. Execute Auto-Trade (strictly PAPER-only)
        asset = best_candidate["asset"]
        leverage = int(self.config.get("leverage", 2))
        
        mode_tag = "[PAPER]"

        self._log("ACTION", f"{mode_tag} Auto-Executing trade for {asset}: {best_candidate['action']} | Spread: {best_candidate['spread_8h_pct']:.2f}% | Margin: ₹{capital:,.0f}")

        res = self.executor.execute_arbitrage(
            asset=asset,
            capital_inr=capital,
            leverage=leverage,
            opportunity=best_candidate,
            live_override=False
        )

        if res.get("success"):
            self.stats["total_trades_opened"] += 1
            self._log("SUCCESS", f"{mode_tag} Hedged position opened for {asset} successfully! Delta leg & CoinDCX leg hedged 1:1.", {"asset": asset, "spread": best_candidate["spread_8h_pct"], "mode": "PAPER"})
        else:
            self._log("WARNING", f"{mode_tag} Auto-trade failed for {asset}: {res.get('message')}")

        # 6. Check existing positions
        self._manage_active_positions(countdown)

    def _manage_active_positions(self, countdown: Dict[str, Any]):
        """Manages existing open positions, checking for cycle completion or target profit."""
        open_pos = [p for p in self.portfolio.data.get("positions", []) if p.get("status") == "OPEN"]
        auto_close_cycles = int(self.config.get("auto_close_after_cycles", 0))

        if auto_close_cycles > 0:
            for p in open_pos:
                if p.get("cycles_completed", 0) >= auto_close_cycles:
                    pos_id = p["id"]
                    asset = p["asset"]
                    self._log("ACTION", f"Target {auto_close_cycles} funding cycle(s) completed for {asset}. Auto-closing position to secure profit...")
                    close_res = self.portfolio.close_position(pos_id)
                    if close_res.get("success"):
                        pnl = close_res.get("net_pnl", 0.0)
                        self.stats["total_funding_captured_inr"] += max(0.0, pnl)
                        self._log("SUCCESS", f"Closed {asset} with Net Profit: +₹{pnl:,.2f} INR!")
