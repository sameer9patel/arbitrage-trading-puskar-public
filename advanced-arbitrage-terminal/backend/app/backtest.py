"""Historical simulation. Clearly NOT live performance: it replays supplied
bars (spot/perp mid or bid/ask + funding settlements) with fees and slippage.
Where true historical bid/ask is unavailable, mid-price replay must be
labelled as such in the UI/report — this function records which was used.
"""
from __future__ import annotations

import math
import statistics
from dataclasses import dataclass


def _finite(value: float, default: float = 0.0) -> float:
    """JSON responses must never contain NaN/Infinity (PR #2 finding 7)."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


@dataclass
class Bar:
    ts_ms: int
    spot_price: float
    perp_price: float
    funding_rate: float = 0.0      # rate settled at this bar (0 if none)
    price_kind: str = "mid"        # "bidask" | "mid"


@dataclass
class BacktestResult:
    bars: int
    price_kind: str
    trades: int
    total_pnl_usd: float
    net_roi_pct: float
    win_rate_pct: float
    max_drawdown_usd: float
    sharpe: float
    # None when there are wins but zero losses (profit factor is undefined,
    # not infinite) — never emit inf/NaN into JSON.
    profit_factor: float | None
    avg_holding_bars: float
    funding_income_usd: float
    fees_usd: float
    trade_pnls_usd: list[float]
    disclaimer: str = "Historical simulation only. Past simulated results do not predict live performance."

    def __post_init__(self) -> None:
        for name in ("total_pnl_usd", "net_roi_pct", "win_rate_pct",
                     "max_drawdown_usd", "sharpe", "avg_holding_bars",
                     "funding_income_usd", "fees_usd"):
            setattr(self, name, _finite(getattr(self, name)))
        if self.profit_factor is not None:
            self.profit_factor = _finite(self.profit_factor) \
                if math.isfinite(float(self.profit_factor)) else None
        self.trade_pnls_usd = [_finite(p) for p in self.trade_pnls_usd]


def run_backtest(bars: list[Bar], *, notional_usd: float = 10_000.0,
                 entry_spread_bps: float = 15.0, exit_spread_bps: float = 2.0,
                 stop_loss_bps: float = -50.0, max_holding_bars: int = 72,
                 fee_bps_per_leg: float = 15.5, slippage_bps_per_leg: float = 2.0) -> BacktestResult:
    if len(bars) < 2:
        return BacktestResult(0, bars[0].price_kind if bars else "mid", 0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, [])
    cost_per_side = (fee_bps_per_leg + slippage_bps_per_leg) / 10_000.0
    round_trip_cost = 4 * cost_per_side  # 2 legs x entry+exit

    pnls: list[float] = []
    funding_total = 0.0
    fees_total = 0.0
    holding: list[int] = []
    equity, peak, max_dd = 0.0, 0.0, 0.0

    i = 0
    while i < len(bars) - 1:
        bar = bars[i]
        spread_bps = (bar.perp_price - bar.spot_price) / bar.spot_price * 10_000 if bar.spot_price else 0.0
        # Scenario A only in backtest v1 (long spot / short perp); requires positive expected net.
        expected_funding_bps = bar.funding_rate * 10_000  # one settlement assumed
        if spread_bps < entry_spread_bps or spread_bps - round_trip_cost * 10_000 + expected_funding_bps <= 0:
            i += 1
            continue
        qty = notional_usd / bar.spot_price
        entry_spread = spread_bps
        funding_income = 0.0
        j = i + 1
        exit_reason = "end"
        while j < len(bars) and (j - i) <= max_holding_bars:
            b = bars[j]
            funding_income += b.funding_rate * b.perp_price * qty  # short receives when rate > 0
            cur_spread_bps = (b.perp_price - b.spot_price) / b.spot_price * 10_000
            pnl_bps = cur_spread_bps - entry_spread
            if cur_spread_bps <= exit_spread_bps:
                exit_reason = "convergence"; break
            if pnl_bps <= stop_loss_bps:
                exit_reason = "stop"; break
            j += 1
        if j >= len(bars):
            j = len(bars) - 1
        exit_bar = bars[j]
        gross = ((exit_bar.perp_price - bar.perp_price) * -1 + (exit_bar.spot_price - bar.spot_price)) * qty
        fees = notional_usd * round_trip_cost
        net = gross - fees + funding_income
        pnls.append(net)
        funding_total += funding_income
        fees_total += fees
        holding.append(j - i)
        equity += net
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
        i = j + 1

    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    total = sum(pnls)
    daily_sharpe = 0.0
    if len(pnls) > 1 and statistics.pstdev(pnls) > 0:
        daily_sharpe = statistics.mean(pnls) / statistics.pstdev(pnls) * math.sqrt(len(pnls))
    # All-winning backtest: profit factor is undefined -> None (JSON null),
    # never float("inf") which Starlette refuses to serialize.
    pf: float | None = (sum(wins) / abs(sum(losses))) if losses and sum(losses) != 0 \
        else (None if wins else 0.0)
    return BacktestResult(
        bars=len(bars), price_kind=bars[0].price_kind, trades=len(pnls),
        total_pnl_usd=round(total, 2),
        net_roi_pct=round(total / notional_usd * 100, 4) if notional_usd else 0.0,
        win_rate_pct=round(len(wins) / len(pnls) * 100, 2) if pnls else 0.0,
        max_drawdown_usd=round(max_dd, 2), sharpe=round(daily_sharpe, 4),
        profit_factor=round(pf, 4) if pf is not None else None,
        avg_holding_bars=round(statistics.mean(holding), 2) if holding else 0.0,
        funding_income_usd=round(funding_total, 2), fees_usd=round(fees_total, 2),
        trade_pnls_usd=[round(p, 2) for p in pnls],
    )
