import logging
import os
import json
import threading
import time
import uuid
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Any, Optional

from .security import atomic_write_json

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")
PORTFOLIO_FILE = os.path.join(DATA_DIR, "portfolio.json")

class PortfolioManager:
    """
    Manages paper-trading balances, open delta-neutral positions,
    simulated order executions, and funding fee accruals.
    """
    USD_INR_RATE = 86.5  # Standard conversion reference

    def __init__(self, initial_balance_inr: float = 200000.0, ledger_manager = None, portfolio_file: Optional[str] = None, risk_manager = None):
        self.initial_balance = initial_balance_inr
        self.portfolio_file = portfolio_file or PORTFOLIO_FILE
        self.risk_manager = risk_manager
        self._lock = threading.RLock()
        os.makedirs(os.path.dirname(self.portfolio_file), exist_ok=True)
        self.data: Dict[str, Any] = self._load()
        if ledger_manager is None:
            try:
                from backend.ledger import LedgerManager
                self.ledger_manager = LedgerManager()
            except Exception:
                self.ledger_manager = None
        else:
            self.ledger_manager = ledger_manager

    def set_risk_manager(self, risk_manager):
        self.risk_manager = risk_manager

    def _load(self) -> Dict[str, Any]:
        if os.path.exists(self.portfolio_file):
            try:
                with open(self.portfolio_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                logger.warning("Failed to load portfolio state: %s", e)
        return {
            "balance_inr": self.initial_balance,
            "locked_margin_inr": 0.0,
            "realized_pnl_inr": 0.0,
            "total_funding_collected_inr": 0.0,
            "positions": [],
            "history": []
        }

    def _save(self):
        with self._lock:
            try:
                atomic_write_json(self.portfolio_file, self.data, indent=2)
            except Exception as e:
                logger.warning("Failed to save portfolio state: %s", e)

    def get_summary(self, mode: Optional[str] = None) -> Dict[str, Any]:
        target_mode = mode.upper() if mode else None
        
        positions = self.data["positions"]
        if target_mode:
            positions = [p for p in positions if p.get("mode", "PAPER") == target_mode]

        unrealized_pnl = sum(p.get("unrealized_pnl_inr", 0.0) for p in positions if p.get("status") == "OPEN")
        funding_pnl = sum(p.get("funding_collected_inr", 0.0) for p in positions if p.get("status") == "OPEN")
        locked_margin = sum(p.get("capital_inr", 0.0) for p in positions if p.get("status") == "OPEN")
        total_value = self.data["balance_inr"] + locked_margin + unrealized_pnl + funding_pnl

        # Calculate exact funding and all-time net PnL without double counting
        closed_funding = sum(h.get("funding_collected_inr", 0.0) for h in self.data.get("history", []))
        total_funding = closed_funding + funding_pnl

        closed_realized_pnl = self.data.get("realized_pnl_inr", 0.0)
        open_fees = sum(p.get("fees_paid_inr", 0.0) for p in positions if p.get("status") == "OPEN")
        open_net_pnl = funding_pnl + unrealized_pnl - open_fees
        all_time_net_pnl = closed_realized_pnl + open_net_pnl

        return {
            "mode": target_mode or "ALL",
            "cash_balance_inr": round(self.data["balance_inr"], 2),
            "locked_margin_inr": round(locked_margin, 2),
            "unrealized_pnl_inr": round(unrealized_pnl, 2),
            "open_funding_pnl_inr": round(funding_pnl, 2),
            "closed_realized_pnl_inr": round(closed_realized_pnl, 2),
            "all_time_net_pnl_inr": round(all_time_net_pnl, 2),
            "total_funding_collected_inr": round(total_funding, 2),
            "total_portfolio_value_inr": round(total_value, 2),
            "open_positions_count": len([p for p in positions if p.get("status") == "OPEN"]),
            "historical_trades_count": len(self.data["history"]),
            "currency": "INR",
            "usd_inr_rate": self.USD_INR_RATE
        }

    def open_position(
        self,
        asset: str,
        capital_inr: float,
        leverage: int,
        opportunity_details: Dict[str, Any],
        mode: str = "PAPER",
        live_details: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """
        Executes a delta-neutral arbitrage entry:
        - Allocates capital equally between Delta and CoinDCX
        - Opens Leg 1 on Delta Exchange (Long or Short)
        - Opens Leg 2 on CoinDCX (Opposite side)
        """
        clean_mode = "LIVE" if mode.upper() == "LIVE" else "PAPER"

        if clean_mode == "PAPER" and capital_inr > self.data["balance_inr"]:
            raise ValueError(f"Insufficient funds: Capital ₹{capital_inr:,.2f} exceeds available ₹{self.data['balance_inr']:,.2f}")

        pos_id = str(uuid.uuid4())[:8]
        capital_per_leg = capital_inr / 2.0
        capital_usd = (capital_inr / self.USD_INR_RATE) * leverage

        delta_price = float(opportunity_details.get("delta_price") or opportunity_details.get("delta_ask") or 1.0)
        cdcx_price = float(opportunity_details.get("cdcx_price") or 1.0)

        leg_delta_side = opportunity_details.get("leg_delta", "LONG")
        leg_cdcx_side = opportunity_details.get("leg_cdcx", "SHORT")

        pos = {
            "id": pos_id,
            "mode": clean_mode,
            "asset": asset,
            "status": "OPEN",
            "entry_time": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
            "capital_inr": capital_inr,
            "leverage": leverage,
            "spread_8h_pct": opportunity_details.get("spread_8h_pct", 0.0),
            "daily_return_pct": opportunity_details.get("daily_return_1x_pct", 0.0) * leverage,
            "live_details": live_details or {},
            "leg_delta": {
                "symbol": opportunity_details.get("delta_symbol", f"{asset}USD"),
                "product_id": opportunity_details.get("delta_product_id"),
                "side": leg_delta_side,
                "entry_price": delta_price,
                "current_price": delta_price,
                "entry_fr_pct": opportunity_details.get("delta_fr_pct", 0.0),
                "margin_inr": capital_per_leg,
                "notional_usd": (capital_per_leg / self.USD_INR_RATE) * leverage,
                "order_id": (live_details or {}).get("delta_order_id")
            },
            "leg_cdcx": {
                "symbol": opportunity_details.get("cdcx_symbol", f"B-{asset}_USDT"),
                "market": opportunity_details.get("cdcx_market", f"{asset}USDT"),
                "side": leg_cdcx_side,
                "entry_price": cdcx_price,
                "current_price": cdcx_price,
                "entry_fr_pct": opportunity_details.get("cdcx_fr_pct", 0.0),
                "margin_inr": capital_per_leg,
                "notional_usd": (capital_per_leg / self.USD_INR_RATE) * leverage,
                "order_id": (live_details or {}).get("coindcx_order_id")
            },
            "cycles_completed": 0,
            "funding_collected_inr": 0.0,
            "unrealized_pnl_inr": 0.0,
            "fees_paid_inr": round(capital_inr * leverage * 0.0004, 2)  # 0.04% entry maker fees
        }

        if clean_mode == "PAPER":
            self.data["balance_inr"] -= capital_inr
            self.data["locked_margin_inr"] += capital_inr

        self.data["positions"].append(pos)
        self._save()

        # Record into Trade History Ledger and Daily Journal
        if self.ledger_manager:
            try:
                self.ledger_manager.record_entry(
                    position_id=pos_id,
                    asset=asset,
                    mode=clean_mode,
                    capital_inr=capital_inr,
                    leverage=leverage,
                    spread_8h_pct=pos.get("spread_8h_pct", 0.0),
                    leg_delta=pos.get("leg_delta", {}),
                    leg_cdcx=pos.get("leg_cdcx", {}),
                    entry_time_ist=pos.get("entry_time")
                )
            except Exception as e:
                print(f"[Ledger] Error recording entry: {e}")

        return pos

    def update_positions(self, delta_perps: Dict[str, Any], cdcx_perps: Dict[str, Any]):
        """Update live mark prices and mark-to-market PnL for open positions."""
        changed = False
        for p in self.data["positions"]:
            if p.get("status") != "OPEN":
                continue

            asset = p["asset"]
            d = delta_perps.get(asset) or delta_perps.get(asset.upper())
            c = cdcx_perps.get(asset) or cdcx_perps.get(asset.upper())

            if d and d.get("mark_price"):
                curr_d_price = float(d["mark_price"])
                p["leg_delta"]["current_price"] = curr_d_price
            if c and c.get("mark_price"):
                curr_c_price = float(c["mark_price"])
                p["leg_cdcx"]["current_price"] = curr_c_price

            # Calculate price PnL for Leg 1 (Delta)
            d_side = p["leg_delta"]["side"]
            d_entry = p["leg_delta"]["entry_price"]
            d_curr = p["leg_delta"]["current_price"]
            d_notional = p["leg_delta"]["notional_usd"]

            if d_entry > 0:
                d_pnl_usd = ((d_curr - d_entry) / d_entry) * d_notional if d_side == "LONG" else ((d_entry - d_curr) / d_entry) * d_notional
            else:
                d_pnl_usd = 0.0

            # Calculate price PnL for Leg 2 (CoinDCX)
            c_side = p["leg_cdcx"]["side"]
            c_entry = p["leg_cdcx"]["entry_price"]
            c_curr = p["leg_cdcx"]["current_price"]
            c_notional = p["leg_cdcx"]["notional_usd"]

            if c_entry > 0:
                c_pnl_usd = ((c_curr - c_entry) / c_entry) * c_notional if c_side == "LONG" else ((c_entry - c_curr) / c_entry) * c_notional
            else:
                c_pnl_usd = 0.0

            # Net price PnL (delta-neutral hedge: ideally cancels out to near zero)
            net_price_pnl_usd = d_pnl_usd + c_pnl_usd
            p["unrealized_pnl_inr"] = round(net_price_pnl_usd * self.USD_INR_RATE, 2)
            changed = True

        if changed:
            self._save()

    def simulate_funding_accrual(self, position_id: str) -> Dict[str, Any]:
        """
        Manually or automatically triggers 1 cycle (8 hours) of funding fee collection
        for testing or at snapshot timestamp.
        """
        for p in self.data["positions"]:
            if p.get("id") == position_id and p.get("status") == "OPEN":
                spread_pct = p.get("spread_8h_pct", 0.0)
                leverage = p.get("leverage", 1)
                capital = p.get("capital_inr", 0.0)

                # Earned funding = Capital * Leverage * (Spread / 100)
                earned_inr = round(capital * leverage * (spread_pct / 100.0), 2)
                p["funding_collected_inr"] = round(p.get("funding_collected_inr", 0.0) + earned_inr, 2)
                p["cycles_completed"] = p.get("cycles_completed", 0) + 1
                self.data["total_funding_collected_inr"] += earned_inr
                self._save()

                if self.ledger_manager:
                    try:
                        self.ledger_manager.record_funding_accrual(
                            position_id=position_id,
                            asset=p["asset"],
                            mode=p.get("mode", "PAPER"),
                            cycle_number=p["cycles_completed"],
                            spread_8h_pct=spread_pct,
                            earned_inr=earned_inr,
                            total_funding_inr=p["funding_collected_inr"]
                        )
                    except Exception as e:
                        print(f"[Ledger] Error recording funding: {e}")

                return {"success": True, "earned_inr": earned_inr, "total_funding": p["funding_collected_inr"]}
        return {"success": False, "message": "Position not found or already closed."}

    def close_position(self, position_id: str) -> Dict[str, Any]:
        """Closes an open hedged arbitrage position and unlocks margin."""
        for p in self.data["positions"]:
            if p.get("id") == position_id and p.get("status") == "OPEN":
                p["status"] = "CLOSED"
                p["exit_time"] = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

                # Exit fees: 0.04% maker
                exit_fees = round(p["capital_inr"] * p["leverage"] * 0.0004, 2)
                p["fees_paid_inr"] += exit_fees

                net_realized_pnl = p.get("funding_collected_inr", 0.0) + p.get("unrealized_pnl_inr", 0.0) - p.get("fees_paid_inr", 0.0)
                p["net_realized_pnl_inr"] = round(net_realized_pnl, 2)

                if p.get("mode", "PAPER") == "PAPER":
                    self.data["locked_margin_inr"] -= p["capital_inr"]
                    self.data["balance_inr"] += (p["capital_inr"] + net_realized_pnl)
                
                self.data["realized_pnl_inr"] += net_realized_pnl
                self.data["history"].append(p)
                self.data["positions"].remove(p)
                self._save()

                if self.risk_manager:
                    try:
                        self.risk_manager.record_pnl(net_realized_pnl)
                    except Exception as e:
                        logger.warning("Error recording PnL to risk manager: %s", e)

                if self.ledger_manager:
                    try:
                        self.ledger_manager.record_exit(
                            position_id=position_id,
                            asset=p["asset"],
                            mode=p.get("mode", "PAPER"),
                            capital_inr=p.get("capital_inr", 0.0),
                            leverage=p.get("leverage", 1),
                            entry_time_ist=p.get("entry_time", ""),
                            exit_time_ist=p.get("exit_time", ""),
                            funding_collected_inr=p.get("funding_collected_inr", 0.0),
                            unrealized_pnl_inr=p.get("unrealized_pnl_inr", 0.0),
                            fees_paid_inr=p.get("fees_paid_inr", 0.0),
                            net_realized_pnl_inr=net_realized_pnl,
                            exit_reason="Take Profit / Funding Cycle Complete",
                            leg_delta=p.get("leg_delta", {}),
                            leg_cdcx=p.get("leg_cdcx", {})
                        )
                    except Exception as e:
                        print(f"[Ledger] Error recording exit: {e}")

                return {"success": True, "closed_position": p, "net_pnl": net_realized_pnl}
        return {"success": False, "message": "Position not found."}

    def reset(self, balance_inr: Optional[float] = None):
        """Resets paper trading portfolio to initial state."""
        self.data = {
            "balance_inr": balance_inr or self.initial_balance,
            "locked_margin_inr": 0.0,
            "realized_pnl_inr": 0.0,
            "total_funding_collected_inr": 0.0,
            "positions": [],
            "history": []
        }
        self._save()
