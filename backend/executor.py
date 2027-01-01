import os
import time
from typing import Dict, Any, Optional
from .portfolio import PortfolioManager
from .delta_client import DeltaClient
from .coindcx_client import CoinDCXClient
from .risk_manager import RiskManager

class ExecutionEngine:
    """
    Centralized Execution Engine for Delta-Neutral Arbitrage Trades.
    Strictly enforces backend trading mode (PAPER vs LIVE), risk limits,
    simultaneous two-leg hedging, order deduplication, and emergency rollback.
    """
    def __init__(
        self,
        portfolio: PortfolioManager,
        delta_client: DeltaClient,
        coindcx_client: CoinDCXClient,
        risk_manager: Optional[RiskManager] = None,
        trading_mode_manager = None,
        paper_only: bool = True
    ):
        self.portfolio = portfolio
        self.delta_client = delta_client
        self.coindcx_client = coindcx_client
        self.risk_manager = risk_manager or RiskManager(paper_only=paper_only)
        self.trading_mode_manager = trading_mode_manager
        self.paper_only = bool(paper_only)

    def set_trading_mode_manager(self, manager):
        self.trading_mode_manager = manager

    @property
    def live_mode_enabled(self) -> bool:
        if self.paper_only:
            return False
        if self.trading_mode_manager:
            return self.trading_mode_manager.is_live()
        return False

    def get_effective_mode(self, live_override: bool = False) -> str:
        """
        Determines effective trading mode.
        Hard PAPER-only lock overrides everything when enabled.
        """
        if self.paper_only:
            return "PAPER"
        if self.trading_mode_manager:
            return self.trading_mode_manager.get_current_mode()
        return "PAPER"

    def execute_arbitrage(
        self,
        asset: str,
        capital_inr: float,
        leverage: int,
        opportunity: Dict[str, Any],
        live_override: bool = False
    ) -> Dict[str, Any]:
        """
        Executes a hedged arbitrage trade strictly respecting the centralized trading mode.
        
        IN PAPER MODE:
        - NEVER contacts live exchanges for order submission.
        - Records simulated paper trade in portfolio.
        
        IN LIVE MODE (disabled under Phase 2 PAPER-only lock):
        - Validates all risk management rules (limits, circuit breaker, deduplication).
        - Places real limit orders on Delta Exchange India & CoinDCX Futures.
        - Provides emergency rollback if one leg fails.
        """
        if live_override and (self.paper_only or not self.live_mode_enabled):
            return {
                "success": False,
                "mode": "PAPER",
                "error_code": "PAPER_ONLY_LOCK",
                "message": "Server-side PAPER-only lock: live order execution is disabled."
            }

        effective_mode = self.get_effective_mode(live_override=live_override)
        is_live = (effective_mode == "LIVE") and not self.paper_only

        # 1. Open positions count check
        open_pos = [p for p in self.portfolio.data.get("positions", []) if p.get("status") == "OPEN"]
        
        # 2. Centralized Risk Validation
        risk_check = self.risk_manager.validate_order(
            asset=asset,
            capital_inr=capital_inr,
            leverage=leverage,
            current_open_positions_count=len(open_pos),
            is_live=is_live
        )
        if not risk_check["valid"]:
            return {
                "success": False,
                "mode": effective_mode,
                "error_code": "RISK_LIMIT_EXCEEDED",
                "message": risk_check["reason"]
            }

        # 3. Handle LIVE Mode Execution
        if is_live:
            return self._execute_live_hedged_trade(
                asset=asset,
                capital_inr=capital_inr,
                leverage=leverage,
                opportunity=opportunity
            )

        # 4. Handle PAPER Mode Execution (Simulation Only)
        return self._execute_paper_simulated_trade(
            asset=asset,
            capital_inr=capital_inr,
            leverage=leverage,
            opportunity=opportunity
        )

    def _execute_paper_simulated_trade(
        self,
        asset: str,
        capital_inr: float,
        leverage: int,
        opportunity: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Strict simulation mode - zero real exchange orders."""
        try:
            pos = self.portfolio.open_position(
                asset=asset,
                capital_inr=capital_inr,
                leverage=leverage,
                opportunity_details=opportunity,
                mode="PAPER"
            )
            return {
                "success": True,
                "mode": "PAPER",
                "status_label": "PAPER TRADING — SIMULATION ONLY",
                "position": pos,
                "message": f"[PAPER] Hedged position opened for {asset}: {opportunity.get('action')} with ₹{capital_inr:,.0f} margin (Simulation)."
            }
        except Exception as e:
            return {"success": False, "mode": "PAPER", "message": str(e)}

    def _execute_live_hedged_trade(
        self,
        asset: str,
        capital_inr: float,
        leverage: int,
        opportunity: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Executes real exchange orders on Delta Exchange India and CoinDCX.
        Includes two-leg verification and emergency recovery.
        """
        if self.paper_only or not self.live_mode_enabled:
            return {
                "success": False,
                "mode": "PAPER",
                "error_code": "PAPER_ONLY_LOCK",
                "message": "Server-side PAPER-only lock: live trade execution is disabled."
            }

        # Safety Check: Verify API Keys
        has_delta = bool(self.delta_client.api_key and self.delta_client.api_secret)
        has_cdcx = bool(self.coindcx_client.api_key and self.coindcx_client.api_secret)

        if not (has_delta and has_cdcx):
            return {
                "success": False,
                "mode": "LIVE",
                "error_code": "CREDENTIALS_MISSING",
                "message": "Live trade rejected: API credentials missing for Delta Exchange India or CoinDCX Futures."
            }

        delta_pid = opportunity.get("delta_product_id")
        delta_side = opportunity.get("leg_delta", "LONG").lower()
        delta_price = opportunity.get("delta_price")
        
        cdcx_pair = opportunity.get("cdcx_symbol")
        cdcx_side = opportunity.get("leg_cdcx", "SHORT").lower()
        cdcx_price = opportunity.get("cdcx_price")

        if not (delta_pid and cdcx_pair and delta_price and cdcx_price):
            return {
                "success": False,
                "mode": "LIVE",
                "error_code": "INVALID_INSTRUMENT_DETAILS",
                "message": f"Incomplete market details for asset {asset}."
            }

        delta_order_res = None
        cdcx_order_res = None

        # Step A: Place Leg 1 (Delta Exchange India)
        try:
            delta_order_res = self.delta_client.place_order(
                product_id=int(delta_pid),
                size=1,
                side="buy" if delta_side == "long" else "sell",
                order_type="limit_order",
                limit_price=delta_price
            )
        except Exception as e:
            return {
                "success": False,
                "mode": "LIVE",
                "error_code": "DELTA_LEG_FAILED",
                "message": f"Leg 1 (Delta India) failed: {e}. No orders placed on CoinDCX."
            }

        # Step B: Place Leg 2 (CoinDCX Futures) with Emergency Safeguard
        try:
            cdcx_order_res = self.coindcx_client.place_order(
                pair=cdcx_pair,
                side="buy" if cdcx_side == "long" else "sell",
                order_type="limit_order",
                price=cdcx_price,
                total_quantity=1.0,
                leverage=leverage
            )
        except Exception as e:
            # EMERGENCY RECOVERY: Leg 1 was sent to Delta, but Leg 2 failed on CoinDCX!
            # We must attempt to cancel or neutralize Leg 1 on Delta so user is not exposed directionally!
            emergency_msg = f"CRITICAL: Leg 1 placed on Delta, but Leg 2 failed on CoinDCX ({e}). "
            try:
                # Place immediate market exit/reverse on Delta to unwind
                unwind_side = "sell" if delta_side == "long" else "buy"
                self.delta_client.place_order(
                    product_id=int(delta_pid),
                    size=1,
                    side=unwind_side,
                    order_type="market_order"
                )
                emergency_msg += "Emergency unwind executed on Delta Exchange. Directional exposure eliminated."
            except Exception as unwind_err:
                emergency_msg += f"Emergency unwind attempt failed ({unwind_err}). MANUAL INTERVENTION REQUIRED on Delta India."

            return {
                "success": False,
                "mode": "LIVE",
                "error_code": "HEDGE_LEG2_FAILED_RECOVERY_ATTEMPTED",
                "message": emergency_msg,
                "delta_order": delta_order_res
            }

        # Step C: Record in Portfolio as LIVE position
        live_details = {
            "delta_order_id": (delta_order_res.get("result") or {}).get("id") if isinstance(delta_order_res, dict) else None,
            "coindcx_order_id": (cdcx_order_res.get("data") or {}).get("id") if isinstance(cdcx_order_res, dict) else None,
            "delta_response": delta_order_res,
            "coindcx_response": cdcx_order_res,
            "placed_at": time.time()
        }

        pos = self.portfolio.open_position(
            asset=asset,
            capital_inr=capital_inr,
            leverage=leverage,
            opportunity_details=opportunity,
            mode="LIVE",
            live_details=live_details
        )

        return {
            "success": True,
            "mode": "LIVE",
            "status_label": "LIVE TRADING — REAL MONEY",
            "position": pos,
            "delta_order": delta_order_res,
            "coindcx_order": cdcx_order_res,
            "message": f"REAL HEDGED ARBITRAGE TRADE EXECUTED for {asset} on Delta Exchange India and CoinDCX Futures!"
        }
