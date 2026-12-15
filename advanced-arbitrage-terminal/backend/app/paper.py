"""Independent paper-trading broker. Virtual balances only; never touches an exchange.

Executions walk the real order book supplied by the caller, charge fees +
a slippage buffer, allow partial fills when depth is insufficient, and
simulate funding settlements for open perpetual legs.
Paper and live portfolios are separate objects by construction.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from .calculations import CostAssumptions, OrderBook, vwap_fill


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


@dataclass
class PaperFill:
    order_id: str
    symbol: str
    market: str          # "spot" | "perp"
    side: str            # "BUY" | "SELL"
    qty_filled: float
    qty_requested: float
    avg_price: float
    fee_usd: float
    status: str          # FILLED | PARTIAL | REJECTED (no depth)


@dataclass
class PaperPosition:
    position_id: str
    symbol: str
    scenario: str
    qty: float
    spot_side: str       # BUY (long spot) or SELL (short spot, scenario B)
    perp_side: str       # SELL (short perp) or BUY (long perp)
    spot_entry_price: float
    perp_entry_price: float
    entry_fees_usd: float
    opened_at_ms: int = 0
    funding_received_usd: float = 0.0
    status: str = "OPEN"  # OPEN | CLOSED | UNMATCHED


@dataclass
class PaperAccount:
    account_id: str = field(default_factory=lambda: _new_id("paper"))
    balance_usd: float = 100_000.0
    realized_pnl_usd: float = 0.0
    funding_received_usd: float = 0.0
    fees_paid_usd: float = 0.0
    positions: list[PaperPosition] = field(default_factory=list)
    fills: list[PaperFill] = field(default_factory=list)
    _orders: dict[str, PaperFill] = field(default_factory=dict, repr=False)
    # In-memory cache of applied funding settlement keys
    # ("{position_id}:{settlement_id}"). The durable ledger is
    # aat_funding_settlements (app/persistence.py); the API checks both so
    # duplicate protection survives restarts.
    _funding_settlements: set[str] = field(default_factory=set, repr=False)

    # --- idempotent single-leg simulation -----------------------------------
    def simulate_leg(self, client_order_id: str, symbol: str, market: str, side: str,
                     qty: float, book: OrderBook, costs: CostAssumptions | None = None) -> PaperFill:
        if client_order_id in self._orders:  # duplicate protection
            return self._orders[client_order_id]
        costs = costs or CostAssumptions()
        levels = book.asks if side == "BUY" else book.bids
        avg, filled = vwap_fill(levels, qty)
        if filled <= 0:
            fill = PaperFill(client_order_id, symbol, market, side, 0.0, qty, 0.0, 0.0, "REJECTED")
            self._orders[client_order_id] = fill
            self.fills.append(fill)
            return fill
        slip_mult = 1 + (costs.slippage_bps / 10_000 if side == "BUY" else -costs.slippage_bps / 10_000)
        exec_price = avg * slip_mult
        rate = costs.fees.spot_taker if market == "spot" else costs.fees.perp_taker
        fee = exec_price * filled * rate
        status = "FILLED" if filled >= qty - 1e-12 else "PARTIAL"
        fill = PaperFill(client_order_id, symbol, market, side, filled, qty, exec_price, fee, status)
        self._orders[client_order_id] = fill
        self.fills.append(fill)
        self.fees_paid_usd += fee
        # Entry/exit/hedge fees are cash charges, deducted exactly once at
        # fill time. The _orders idempotency map above guarantees a retried
        # client_order_id returns the original fill without re-deducting,
        # and partial fills charge fee only on the filled quantity.
        self.balance_usd -= fee
        return fill

    # --- funding simulation ---------------------------------------------------
    def funding_key(self, position: PaperPosition, settlement_id: str) -> str:
        return f"{position.position_id}:{settlement_id}"

    def has_seen_funding(self, key: str) -> bool:
        return key in self._funding_settlements

    def apply_funding(self, position: PaperPosition, funding_rate: float, perp_price: float,
                      settlement_id: str | None = None) -> float:
        """One settlement. Short perp receives when rate>0; long perp receives when rate<0.

        Idempotent when `settlement_id` is given (funding-idempotency fix):
        a duplicate settlement for the same position returns 0.0 and changes
        neither balance nor cumulative funding — hence it also cannot enter
        daily PnL twice at close. The settlement_id must be the exchange's
        own settlement timestamp/unique id; it is never derived from
        rate/price. Calls without an id keep legacy behaviour (direct
        unit-test/internal use only); the HTTP endpoint requires an id.
        """
        if position.status != "OPEN":
            return 0.0
        if settlement_id is not None:
            key = self.funding_key(position, settlement_id)
            if key in self._funding_settlements:
                return 0.0
            self._funding_settlements.add(key)
        received = (-funding_rate if position.perp_side == "BUY" else funding_rate) \
            * perp_price * position.qty
        position.funding_received_usd += received
        self.funding_received_usd += received
        self.balance_usd += received
        return received

    def close_position(self, position: PaperPosition, spot_book: OrderBook,
                       perp_book: OrderBook, costs: CostAssumptions | None = None) -> dict:
        """Idempotent close (PR #2 finding 4).

        A second call on a non-OPEN position is a no-op: it books no PnL,
        charges no fees and creates no fills. Close legs use deterministic
        order ids (per position) so even fill-level retries are idempotent.
        Partial close fills book PnL only on the filled quantity and leave
        the position UNMATCHED for operator handling — never silently CLOSED.
        """
        if position.status != "OPEN":
            return {"spot_pnl_usd": 0.0, "perp_pnl_usd": 0.0, "exit_fees_usd": 0.0,
                    "entry_fees_usd": 0.0,
                    "funding_received_usd": position.funding_received_usd,
                    "net_pnl_usd": 0.0, "already_closed": True,
                    "position_status": position.status}
        costs = costs or CostAssumptions()
        spot_close_side = "SELL" if position.spot_side == "BUY" else "BUY"
        perp_close_side = "SELL" if position.perp_side == "BUY" else "BUY"
        f1 = self.simulate_leg(f"close:{position.position_id}:spot", position.symbol, "spot",
                               spot_close_side, position.qty, spot_book, costs)
        f2 = self.simulate_leg(f"close:{position.position_id}:perp", position.symbol, "perp",
                               perp_close_side, position.qty, perp_book, costs)
        # PnL on FILLED quantities only (signed by original side).
        # Fee accounting (entry-fee fix): entry and exit fees were already
        # deducted from balance at fill time by simulate_leg (exactly once).
        # Realized PnL therefore charges them here — entry fees pro-rated by
        # the closed fraction, exit fees in full — while balance at close
        # moves only by the price PnL. Invariant for a full round trip:
        #   balance_delta == net_pnl_usd == price_pnl - entry - exit + funding
        #   realized_pnl_usd delta == net_pnl_usd - funding_received
        spot_pnl = (f1.avg_price - position.spot_entry_price) * f1.qty_filled \
            * (1 if position.spot_side == "BUY" else -1) if f1.qty_filled else 0.0
        perp_pnl = (f2.avg_price - position.perp_entry_price) * f2.qty_filled \
            * (1 if position.perp_side == "BUY" else -1) if f2.qty_filled else 0.0
        exit_fees = f1.fee_usd + f2.fee_usd
        price_pnl = spot_pnl + perp_pnl
        closed_qty = min(f1.qty_filled, f2.qty_filled)
        closed_frac = (closed_qty / position.qty) if position.qty > 0 else 0.0
        entry_charge = position.entry_fees_usd * min(1.0, closed_frac)
        realized_delta = price_pnl - entry_charge - exit_fees
        self.realized_pnl_usd += realized_delta
        self.balance_usd += price_pnl
        fully_closed = (f1.qty_filled >= position.qty - 1e-12
                        and f2.qty_filled >= position.qty - 1e-12)
        position.status = "CLOSED" if fully_closed else "UNMATCHED"
        return {"spot_pnl_usd": spot_pnl, "perp_pnl_usd": perp_pnl,
                "exit_fees_usd": exit_fees, "entry_fees_usd": entry_charge,
                "funding_received_usd": position.funding_received_usd,
                "net_pnl_usd": realized_delta + position.funding_received_usd,
                "already_closed": False, "position_status": position.status,
                "fully_closed": fully_closed}
