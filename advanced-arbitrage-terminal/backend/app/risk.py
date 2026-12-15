"""Independent AAT risk controls. PAPER-first; a blocked trade never auto-retries."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date


@dataclass
class RiskLimits:
    max_capital_allocation_usd: float = 50_000.0
    max_trade_exposure_usd: float = 10_000.0
    max_daily_loss_usd: float = 500.0
    max_open_positions: int = 5
    max_leverage: float = 1.0            # spot-perp pairs here are ~1x by construction
    min_liquidation_distance_pct: float = 20.0
    max_slippage_bps: float = 10.0
    min_book_depth_usd: float = 1_000.0
    funding_reversal_threshold: float = 0.001   # |rate| sign flip beyond this blocks new entries
    spread_expansion_threshold_bps: float = 50.0
    max_unhedged_exposure_usd: float = 0.0      # zero tolerance: unmatched leg must be hedged/closed
    max_holding_hours: float = 72.0


@dataclass
class RiskState:
    limits: RiskLimits = field(default_factory=RiskLimits)
    kill_switch: bool = False
    day: date = field(default_factory=date.today)
    realized_pnl_today_usd: float = 0.0
    open_positions: int = 0
    allocated_capital_usd: float = 0.0
    unhedged_exposure_usd: float = 0.0

    def _roll_day(self) -> None:
        today = date.today()
        if today != self.day:
            self.day = today
            self.realized_pnl_today_usd = 0.0

    @property
    def daily_loss_circuit_breaker_tripped(self) -> bool:
        self._roll_day()
        return self.realized_pnl_today_usd <= -abs(self.limits.max_daily_loss_usd)

    def record_realized_pnl(self, pnl_usd: float) -> None:
        self._roll_day()
        self.realized_pnl_today_usd += pnl_usd

    def check_new_trade(self, *, notional_usd: float, book_depth_usd: float,
                        slippage_bps: float, leverage: float = 1.0,
                        funding_sign_flip: bool = False) -> tuple[bool, list[str]]:
        self._roll_day()
        reasons: list[str] = []
        if self.kill_switch:
            reasons.append("Global kill switch is ON")
        if self.daily_loss_circuit_breaker_tripped:
            reasons.append("Daily loss circuit breaker tripped")
        if self.open_positions >= self.limits.max_open_positions:
            reasons.append(f"Max open positions ({self.limits.max_open_positions}) reached")
        if notional_usd > self.limits.max_trade_exposure_usd:
            reasons.append(f"Trade ${notional_usd:,.2f} exceeds max trade exposure ${self.limits.max_trade_exposure_usd:,.2f}")
        if self.allocated_capital_usd + notional_usd > self.limits.max_capital_allocation_usd:
            reasons.append("Max capital allocation would be exceeded")
        if leverage > self.limits.max_leverage:
            reasons.append(f"Leverage {leverage}x exceeds max {self.limits.max_leverage}x")
        if book_depth_usd < self.limits.min_book_depth_usd:
            reasons.append(f"Book depth ${book_depth_usd:,.2f} below minimum ${self.limits.min_book_depth_usd:,.2f}")
        if slippage_bps > self.limits.max_slippage_bps:
            reasons.append(f"Slippage {slippage_bps:.1f} bps exceeds max {self.limits.max_slippage_bps} bps")
        if funding_sign_flip:
            reasons.append("Funding sign reversal beyond threshold")
        if self.unhedged_exposure_usd > self.limits.max_unhedged_exposure_usd:
            reasons.append(f"Unhedged exposure ${self.unhedged_exposure_usd:,.2f} exceeds limit")
        return (len(reasons) == 0, reasons)

    def trip_kill_switch(self) -> None:
        self.kill_switch = True

    def reset_kill_switch(self) -> None:
        # Operator-only action via the API; resets never happen automatically.
        self.kill_switch = False
