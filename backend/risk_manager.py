import logging
import math
import os
import json
import threading
import time
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, Optional

from .security import atomic_write_json

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")
RISK_STATE_FILE = os.path.join(DATA_DIR, "risk_state.json")

class RiskManager:
    """
    Enforces risk limits, daily loss circuit breakers, leverage bounds,
    and order deduplication for both Paper and Live trading modes.
    """
    def __init__(
        self,
        max_leverage: int = 2,
        max_capital_per_trade_inr: float = 100000.0,
        max_open_positions: int = 5,
        max_daily_loss_inr: float = 10000.0,
        state_file: Optional[str] = None,
        paper_only: bool = True
    ):
        self.max_leverage = max_leverage
        self.max_capital_per_trade_inr = max_capital_per_trade_inr
        self.max_open_positions = max_open_positions
        self.max_daily_loss_inr = max_daily_loss_inr
        self.state_file = state_file or RISK_STATE_FILE
        self.paper_only = bool(paper_only)
        self._lock = threading.RLock()

        os.makedirs(os.path.dirname(self.state_file), exist_ok=True)
        self.state = self._load_state()
        self.recent_orders: Dict[str, float] = {}  # asset -> timestamp for deduplication

    def _load_state(self) -> Dict[str, Any]:
        today_str = datetime.now(IST).strftime("%Y-%m-%d")
        default_state = {
            "date": today_str,
            "daily_realized_loss_inr": 0.0,
            "daily_realized_profit_inr": 0.0,
            "circuit_breaker_triggered": False,
            "circuit_breaker_reason": None,
            "circuit_breaker_timestamp": None,
            "emergency_halt": False
        }
        if os.path.exists(self.state_file):
            try:
                with open(self.state_file, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                    # If date matches, keep circuit breaker state; if new day, reset daily loss but preserve halt if active
                    if saved.get("date") == today_str:
                        return saved
                    else:
                        # New day: carry over emergency halt if set, but fresh daily loss counters
                        default_state["emergency_halt"] = bool(saved.get("emergency_halt", False))
                        return default_state
            except Exception as e:
                logger.warning("Failed to load risk state: %s", e)
        return default_state

    def _save_state(self):
        try:
            atomic_write_json(self.state_file, self.state, indent=2)
        except Exception as e:
            logger.warning("Failed to save risk state: %s", e)

    def reset_circuit_breaker(self, clear_emergency_halt: bool = False):
        """Manually or programmatically reset the circuit breaker and daily realized loss counters."""
        with self._lock:
            today_str = datetime.now(IST).strftime("%Y-%m-%d")
            self.state["date"] = today_str
            self.state["circuit_breaker_triggered"] = False
            self.state["circuit_breaker_reason"] = None
            self.state["circuit_breaker_timestamp"] = None
            self.state["daily_realized_loss_inr"] = 0.0
            if clear_emergency_halt:
                self.state["emergency_halt"] = False
            self._save_state()

    def check_circuit_breaker(self) -> Dict[str, Any]:
        """Returns current circuit breaker and risk halt status."""
        with self._lock:
            today_str = datetime.now(IST).strftime("%Y-%m-%d")
            if self.state.get("date") != today_str:
                # Refresh for new day (emergency_halt intentionally preserved)
                self.state["date"] = today_str
                self.state["daily_realized_loss_inr"] = 0.0
                self.state["daily_realized_profit_inr"] = 0.0
                self.state["circuit_breaker_triggered"] = False
                self.state["circuit_breaker_reason"] = None
                self.state["circuit_breaker_timestamp"] = None
                self._save_state()

            # Self-healing guard if loss counter meets/exceeds limit without flag set
            daily_loss = float(self.state.get("daily_realized_loss_inr", 0.0))
            if daily_loss >= self.max_daily_loss_inr and not self.state.get("circuit_breaker_triggered"):
                self.state["circuit_breaker_triggered"] = True
                self.state["circuit_breaker_reason"] = (
                    f"Daily loss limit of ₹{self.max_daily_loss_inr:,.0f} INR reached! Total daily loss: ₹{daily_loss:,.2f} INR."
                )
                self.state["circuit_breaker_timestamp"] = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
                self._save_state()

            return {
                "circuit_breaker_triggered": bool(self.state.get("circuit_breaker_triggered", False)),
                "circuit_breaker_reason": self.state.get("circuit_breaker_reason"),
                "emergency_halt": bool(self.state.get("emergency_halt", False)),
                "daily_realized_loss_inr": daily_loss,
                "daily_realized_profit_inr": float(self.state.get("daily_realized_profit_inr", 0.0)),
                "max_daily_loss_inr": self.max_daily_loss_inr,
                "max_leverage": self.max_leverage,
                "max_capital_per_trade_inr": self.max_capital_per_trade_inr,
                "max_open_positions": self.max_open_positions,
                "paper_only_lock": self.paper_only,
            }

    def trigger_circuit_breaker(self, reason: str):
        """Trips the circuit breaker, stopping all new trades."""
        with self._lock:
            self.state["circuit_breaker_triggered"] = True
            self.state["circuit_breaker_reason"] = reason
            self.state["circuit_breaker_timestamp"] = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
            self._save_state()

    def set_emergency_halt(self, enabled: bool):
        """Manual emergency trading halt."""
        with self._lock:
            self.state["emergency_halt"] = bool(enabled)
            self._save_state()

    def record_pnl(self, pnl_inr: float):
        """Record trade profit/loss and trip circuit breaker if loss exceeds daily threshold."""
        if isinstance(pnl_inr, bool) or not isinstance(pnl_inr, (int, float)) or not math.isfinite(pnl_inr):
            raise ValueError("pnl_inr must be a finite number.")
        with self._lock:
            today_str = datetime.now(IST).strftime("%Y-%m-%d")
            if self.state.get("date") != today_str:
                self.state["date"] = today_str
                self.state["daily_realized_loss_inr"] = 0.0
                self.state["daily_realized_profit_inr"] = 0.0
                self.state["circuit_breaker_triggered"] = False
                self.state["circuit_breaker_reason"] = None
                self.state["circuit_breaker_timestamp"] = None

            if pnl_inr < 0:
                loss = abs(float(pnl_inr))
                self.state["daily_realized_loss_inr"] = round(float(self.state.get("daily_realized_loss_inr", 0.0)) + loss, 2)
                if self.state["daily_realized_loss_inr"] >= self.max_daily_loss_inr:
                    self.trigger_circuit_breaker(
                        f"Daily loss limit of ₹{self.max_daily_loss_inr:,.0f} INR reached! Total daily loss: ₹{self.state['daily_realized_loss_inr']:,.2f} INR."
                    )
            else:
                self.state["daily_realized_profit_inr"] = round(float(self.state.get("daily_realized_profit_inr", 0.0)) + float(pnl_inr), 2)

            self._save_state()

    def validate_order(
        self,
        asset: str,
        capital_inr: float,
        leverage: int,
        current_open_positions_count: int,
        is_live: bool = False
    ) -> Dict[str, Any]:
        """
        Validates order parameters against strict risk management rules.
        """
        with self._lock:
            # 0. Hard PAPER-only lock
            if is_live and self.paper_only:
                return {"valid": False, "reason": "Server-side PAPER-only lock: live orders are disabled."}

            # 1. Emergency halt check
            if self.state.get("emergency_halt"):
                return {"valid": False, "reason": "Trading is currently halted due to an active Emergency Trading Halt."}

            # 2. Circuit breaker check
            cb = self.check_circuit_breaker()
            if cb.get("circuit_breaker_triggered"):
                return {"valid": False, "reason": f"Circuit breaker active: {cb.get('circuit_breaker_reason')}"}

            # 3. Leverage limit check
            if isinstance(leverage, bool) or not isinstance(leverage, int):
                return {"valid": False, "reason": "Leverage must be an integer."}
            if leverage > self.max_leverage:
                return {"valid": False, "reason": f"Requested leverage {leverage}x exceeds maximum safety limit of {self.max_leverage}x."}
            if leverage < 1:
                return {"valid": False, "reason": "Leverage must be at least 1x."}

            # 4. Capital per trade check
            if isinstance(capital_inr, bool) or not isinstance(capital_inr, (int, float)) or not math.isfinite(capital_inr):
                return {"valid": False, "reason": "Trade capital must be a finite number."}
            if capital_inr > self.max_capital_per_trade_inr:
                return {
                    "valid": False,
                    "reason": f"Trade capital ₹{capital_inr:,.0f} exceeds maximum allowed per trade (₹{self.max_capital_per_trade_inr:,.0f} INR)."
                }
            if capital_inr < 1000.0:
                return {"valid": False, "reason": "Minimum margin per trade is ₹1,000 INR."}

            # 5. Position count limit
            if current_open_positions_count >= self.max_open_positions:
                return {
                    "valid": False,
                    "reason": f"Maximum open position limit ({self.max_open_positions}) reached. Close an existing position before opening new trades."
                }

            # 6. Order Deduplication (anti-spam / double click protection)
            now = time.time()
            asset_upper = asset.upper().strip()
            last_order_time = self.recent_orders.get(asset_upper, 0)
            if (now - last_order_time) < 10.0:
                return {
                    "valid": False,
                    "reason": f"Duplicate order protection: An order for {asset_upper} was submitted within the last 10 seconds. Please wait."
                }

            self.recent_orders[asset_upper] = now
            return {"valid": True, "reason": "All risk limits satisfied."}
