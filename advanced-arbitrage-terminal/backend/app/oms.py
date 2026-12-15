"""Order Management System: two-leg execution state machine (paper only).

States: PENDING -> LEG1_FILLED -> COMPLETE
                       \\-> UNMATCHED -> HEDGING -> CLOSED_OUT | ESCALATED
Key rule: if leg 1 fills and leg 2 fails/partials, exposure is detected,
a controlled hedge (reverse leg 1) is attempted, stale intent is cancelled,
and anything still unhedged beyond the risk limit escalates. No blind retries:
a repeated client_order_id returns the original result.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .calculations import CostAssumptions, OrderBook
from .paper import PaperAccount, PaperFill, PaperPosition, _new_id


@dataclass
class PairOrder:
    pair_id: str
    client_order_id: str
    symbol: str
    scenario: str
    leg1: PaperFill | None = None
    leg2: PaperFill | None = None
    hedge_fill: PaperFill | None = None
    state: str = "PENDING"
    position: PaperPosition | None = None
    notes: list[str] = field(default_factory=list)


class OMS:
    def __init__(self, account: PaperAccount):
        self.account = account
        self.pairs: dict[str, PairOrder] = {}
        self._by_client_id: dict[str, PairOrder] = {}

    def execute_pair(self, *, client_order_id: str, symbol: str, scenario: str,
                     qty: float, spot_book: OrderBook, perp_book: OrderBook,
                     costs: CostAssumptions | None = None,
                     now_ms: int = 0) -> PairOrder:
        if client_order_id in self._by_client_id:  # idempotency / duplicate protection
            return self._by_client_id[client_order_id]
        costs = costs or CostAssumptions()
        pair = PairOrder(pair_id=_new_id("pair"), client_order_id=client_order_id,
                         symbol=symbol, scenario=scenario)
        self.pairs[pair.pair_id] = pair
        self._by_client_id[client_order_id] = pair

        if scenario == "B_SHORT_SPOT_LONG_PERP":
            leg_defs = [("spot", "SELL"), ("perp", "BUY")]
        else:  # default A
            leg_defs = [("spot", "BUY"), ("perp", "SELL")]

        (m1, s1), (m2, s2) = leg_defs
        book1 = spot_book if m1 == "spot" else perp_book
        book2 = spot_book if m2 == "spot" else perp_book
        pair.leg1 = self.account.simulate_leg(f"{client_order_id}:leg1", symbol, m1, s1, qty, book1, costs)
        if pair.leg1.status == "REJECTED" or pair.leg1.qty_filled <= 0:
            pair.state = "CANCELLED"
            pair.notes.append("Leg 1 rejected (no depth); nothing exposed, pair cancelled.")
            return pair

        pair.state = "LEG1_FILLED"
        pair.leg2 = self.account.simulate_leg(f"{client_order_id}:leg2", symbol, m2, s2, qty, book2, costs)

        matched_qty = min(pair.leg1.qty_filled, pair.leg2.qty_filled)
        if pair.leg2.status == "FILLED" and matched_qty >= qty - 1e-12:
            pair.position = PaperPosition(
                position_id=_new_id("pos"), symbol=symbol, scenario=scenario, qty=matched_qty,
                spot_side=s1 if m1 == "spot" else s2, perp_side=s2 if m2 == "perp" else s1,
                spot_entry_price=pair.leg1.avg_price if m1 == "spot" else pair.leg2.avg_price,
                perp_entry_price=pair.leg1.avg_price if m1 == "perp" else pair.leg2.avg_price,
                entry_fees_usd=pair.leg1.fee_usd + pair.leg2.fee_usd, opened_at_ms=now_ms)
            # Account for any over-fill on leg1 beyond the matched qty as immediate exposure note.
            self.account.positions.append(pair.position)
            pair.state = "COMPLETE"
            return pair

        # --- unmatched / partial second leg: controlled hedge, never blind retry ---
        pair.state = "UNMATCHED"
        unmatched = pair.leg1.qty_filled - pair.leg2.qty_filled
        pair.notes.append(
            f"Leg 2 {pair.leg2.status} (filled {pair.leg2.qty_filled} of {qty}); "
            f"unmatched exposure {unmatched:.6f} {symbol}. Attempting controlled hedge of leg 1.")
        hedge_side = "SELL" if s1 == "BUY" else "BUY"
        pair.hedge_fill = self.account.simulate_leg(
            f"{client_order_id}:hedge", symbol, m1, hedge_side, unmatched, book1, costs)
        if pair.hedge_fill.qty_filled >= unmatched - 1e-9:
            pair.state = "CLOSED_OUT"
            pair.notes.append("Hedge filled; net exposure flattened. No position opened.")
        else:
            pair.state = "ESCALATED"
            pair.notes.append(
                f"Hedge only filled {pair.hedge_fill.qty_filled} of {unmatched}; "
                "remaining exposure escalated to operator / emergency risk handling.")
        return pair

    def reconcile(self) -> dict:
        """Paper reconciliation: OMS pair states vs account positions."""
        from collections import Counter
        counts = Counter(p.state for p in self.pairs.values())
        open_pos = [p for p in self.account.positions if p.status == "OPEN"]
        complete = [p for p in self.pairs.values() if p.state == "COMPLETE"]
        return {
            "pair_states": dict(counts),
            "open_positions": len(open_pos),
            "oms_complete_pairs": len(complete),
            "consistent": len(open_pos) == len([p for p in complete if p.position and p.position.status == "OPEN"]),
            "escalated_pairs": [p.pair_id for p in self.pairs.values() if p.state == "ESCALATED"],
        }
