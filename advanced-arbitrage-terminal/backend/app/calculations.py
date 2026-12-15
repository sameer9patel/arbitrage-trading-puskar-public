"""Pure, testable arbitrage economics. No I/O, no exchange assumptions.

Conventions (verified against Binance/Bybit perpetual funding docs):
- Positive funding rate: longs PAY shorts. A short perpetual position receives.
- Negative funding rate: shorts PAY longs. A long perpetual position receives.

Scenario A (funding >= 0 mainly): buy spot, sell perpetual.
Scenario B (margin/borrow only): short spot via borrow, buy perpetual.
If spot borrowing is unsupported for an exchange, scenario B must not be offered.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class BookLevel:
    price: float
    qty: float


@dataclass
class OrderBook:
    symbol: str
    bids: list[BookLevel] = field(default_factory=list)  # desc by price
    asks: list[BookLevel] = field(default_factory=list)  # asc by price
    ts_ms: int = 0

    @property
    def best_bid(self) -> float:
        return self.bids[0].price if self.bids else 0.0

    @property
    def best_ask(self) -> float:
        return self.asks[0].price if self.asks else 0.0


@dataclass
class FeeSchedule:
    spot_taker: float = 0.0010   # 0.10%
    perp_taker: float = 0.00055  # 0.055%
    spot_maker: float = 0.0010
    perp_maker: float = 0.0002


@dataclass
class CostAssumptions:
    fees: FeeSchedule = field(default_factory=FeeSchedule)
    slippage_bps: float = 2.0            # per leg, applied to traded notional
    borrow_rate_annual: float = 0.10     # only scenario B
    financing_rate_annual: float = 0.0   # margin interest on perp collateral, if any
    other_cost_usd: float = 0.0


@dataclass
class Opportunity:
    symbol: str
    scenario: str                 # "A_LONG_SPOT_SHORT_PERP" | "B_SHORT_SPOT_LONG_PERP" | "FUNDING_ONLY"
    qty: float
    spot_bid: float
    spot_ask: float
    perp_bid: float
    perp_ask: float
    gross_spread_usd: float       # per unit, before costs (excl. funding)
    entry_fees_usd: float
    exit_fees_usd: float
    slippage_usd: float
    borrow_cost_usd: float
    financing_cost_usd: float
    funding_income_usd: float     # signed: negative = you pay funding
    net_expected_profit_usd: float
    net_bps: float                # net profit / deployed notional * 10_000
    break_even_spread_bps: float  # gross spread needed to cover all non-spread costs
    expected_roi_pct: float       # net / deployed notional over holding period
    funding_rate: float           # per settlement interval
    settlements_held: int
    executable_qty: float         # limited by shallower book side
    score: float                  # 0-100 ranking score (not an execution signal by itself)
    reasons: list[str] = field(default_factory=list)


def vwap_fill(levels: list[BookLevel], qty: float) -> tuple[float, float]:
    """Return (avg_price, filled_qty) walking the book. Never assumes top-of-book size."""
    if qty <= 0:
        return 0.0, 0.0
    remaining, notional, filled = qty, 0.0, 0.0
    for lvl in levels:
        if remaining <= 0:
            break
        take = min(lvl.qty, remaining)
        notional += take * lvl.price
        filled += take
        remaining -= take
    if filled == 0:
        return 0.0, 0.0
    return notional / filled, filled


CLOCK_SKEW_TOLERANCE_MS = 5_000


def book_is_stale(book: OrderBook, now_ms: int, max_age_ms: int | None) -> bool:
    """Freshness gate for order-book timestamps (LOW hardening).

    - Disabled when max_age_ms is None or <= 0.
    - Missing timestamp (ts_ms <= 0) is stale: freshness cannot be proven.
      (Live REST adapters stamp receipt time in fetch_book; locally
      constructed books in unit tests simply don't enable the gate.)
    - Clock anomalies: a timestamp more than CLOCK_SKEW_TOLERANCE_MS in
      the future is rejected; smaller future skew counts as age 0.
    - Boundary: age == max_age_ms is still fresh.
    """
    if max_age_ms is None or max_age_ms <= 0:
        return False
    if book.ts_ms <= 0:
        return True
    age = now_ms - book.ts_ms
    if age < -CLOCK_SKEW_TOLERANCE_MS:
        return True
    return age > max_age_ms


def _score(net_bps: float, executable_notional: float, funding_rate: float) -> float:
    # Ranking only. Execution additionally requires risk checks + book depth + freshness.
    s = max(0.0, min(50.0, net_bps))                       # up to 50 pts for net bps
    s += max(0.0, min(30.0, executable_notional / 1000.0))  # liquidity up to 30
    s += max(0.0, min(20.0, abs(funding_rate) * 10000.0))   # funding magnitude up to 20
    return round(s, 2)


def evaluate(
    symbol: str,
    spot: OrderBook,
    perp: OrderBook,
    *,
    notional_usd: float,
    funding_rate: float,
    settlements_held: int = 1,
    holding_days: float = 1.0,
    costs: CostAssumptions | None = None,
    allow_short_spot: bool = False,
    volatility_bps: float = 0.0,
    max_book_age_ms: int | None = None,
    now_ms: int | None = None,
) -> Opportunity | None:
    """Evaluate both scenarios from executable (depth-walked) prices; return the better net one.

    Returns None if either book is empty/crossed or depth is zero.
    Freshness (LOW hardening): when BOTH max_book_age_ms (> 0) and now_ms
    are supplied, a stale/missing/far-future-timestamped book on either
    market rejects the opportunity. Omitting either parameter disables
    the gate (existing direct/unit-test callers).
    """
    costs = costs or CostAssumptions()
    if not spot.bids or not spot.asks or not perp.bids or not perp.asks:
        return None
    if now_ms is not None and max_book_age_ms is not None and max_book_age_ms > 0:
        if book_is_stale(spot, now_ms, max_book_age_ms) or book_is_stale(perp, now_ms, max_book_age_ms):
            return None
    if spot.best_bid <= 0 or perp.best_bid <= 0 or spot.best_ask < spot.best_bid or perp.best_ask < perp.best_bid:
        return None

    ref_price = (spot.best_bid + perp.best_bid) / 2
    qty = notional_usd / ref_price if ref_price else 0.0
    if qty <= 0:
        return None

    candidates: list[Opportunity] = []

    spot_mid = (spot.best_bid + spot.best_ask) / 2
    perp_mid = (perp.best_bid + perp.best_ask) / 2

    def build(scenario: str, buy_price: float, sell_price: float, buy_filled: float,
              sell_filled: float, buy_is_spot: bool, borrow: float) -> Opportunity:
        exec_qty = min(buy_filled, sell_filled)
        gross_per_unit = sell_price - buy_price
        gross = gross_per_unit * exec_qty
        # Entry: pay taker on both legs at their executable prices.
        entry_fees = buy_price * exec_qty * (costs.fees.spot_taker if buy_is_spot else costs.fees.perp_taker) \
            + sell_price * exec_qty * (costs.fees.perp_taker if buy_is_spot else costs.fees.spot_taker)
        # Exit (exit-fee fix): each leg closes in its OWN market at that
        # market's converged reference price (its entry mid). The spot leg
        # pays the spot taker rate on the spot mid; the perp leg pays the
        # perp taker rate on the perp mid — independent of scenario
        # direction, since both legs are closed either way.
        exit_fees = exec_qty * (spot_mid * costs.fees.spot_taker
                                + perp_mid * costs.fees.perp_taker)
        slippage = (buy_price + sell_price) * exec_qty * costs.slippage_bps / 10_000 * 2  # entry+exit, both legs
        # Perp reference price: the sold leg in A, the bought leg in B.
        perp_price = sell_price if buy_is_spot else buy_price
        financing = perp_price * exec_qty * costs.financing_rate_annual * holding_days / 365.0
        # Funding: short perp receives when rate>0; long perp receives when rate<0.
        signed = funding_rate if buy_is_spot else -funding_rate
        funding_income = signed * perp_price * exec_qty * settlements_held
        net = (gross - entry_fees - exit_fees - slippage - borrow - financing - costs.other_cost_usd + funding_income)
        deployed = exec_qty * (buy_price + sell_price) / 1.0  # spot + perp margin notional (gross)
        net_notional = exec_qty * buy_price
        non_spread_costs = entry_fees + exit_fees + slippage + borrow + financing + costs.other_cost_usd - funding_income
        reasons = []
        if funding_income > 0:
            reasons.append(f"Funding income ${funding_income:.2f} over {settlements_held} settlement(s) at {funding_rate:.4%}")
        elif funding_income < 0:
            reasons.append(f"Funding cost ${-funding_income:.2f} (you pay {funding_rate:.4%} per settlement)")
        if volatility_bps > 50:
            reasons.append(f"Elevated volatility ({volatility_bps:.0f} bps) increases convergence risk")
        return Opportunity(
            symbol=symbol, scenario=scenario, qty=exec_qty,
            spot_bid=spot.best_bid, spot_ask=spot.best_ask, perp_bid=perp.best_bid, perp_ask=perp.best_ask,
            gross_spread_usd=gross, entry_fees_usd=entry_fees, exit_fees_usd=exit_fees,
            slippage_usd=slippage, borrow_cost_usd=borrow, financing_cost_usd=financing,
            funding_income_usd=funding_income, net_expected_profit_usd=net,
            net_bps=(net / net_notional * 10_000) if net_notional else 0.0,
            break_even_spread_bps=(non_spread_costs / net_notional * 10_000) if net_notional else 0.0,
            expected_roi_pct=(net / deployed * 100) if deployed else 0.0,
            funding_rate=funding_rate, settlements_held=settlements_held,
            executable_qty=exec_qty,
            score=_score((net / net_notional * 10_000) if net_notional else 0.0,
                         exec_qty * ref_price, funding_rate),
            reasons=reasons,
        )

    # Scenario A: buy spot (walk asks), sell perp (walk bids)
    buy_px, buy_fill = vwap_fill(spot.asks, qty)
    sell_px, sell_fill = vwap_fill(perp.bids, qty)
    if buy_fill > 0 and sell_fill > 0:
        candidates.append(build("A_LONG_SPOT_SHORT_PERP", buy_px, sell_px, buy_fill, sell_fill, True, 0.0))

    # Scenario B: short spot (walk bids, borrow cost), buy perp (walk asks)
    if allow_short_spot:
        short_px, short_fill = vwap_fill(spot.bids, qty)
        buy_perp_px, buy_perp_fill = vwap_fill(perp.asks, qty)
        if short_fill > 0 and buy_perp_fill > 0:
            exec_qty = min(short_fill, buy_perp_fill)
            borrow = short_px * exec_qty * costs.borrow_rate_annual * holding_days / 365.0
            candidates.append(build("B_SHORT_SPOT_LONG_PERP", buy_perp_px, short_px,
                                    buy_perp_fill, short_fill, False, borrow))
    if not candidates:
        return None
    return max(candidates, key=lambda o: o.net_expected_profit_usd)
