"""Order Management System: two-leg execution state machine (paper only).

States: PENDING -> LEG1_FILLED -> COMPLETE
                       \\-> UNMATCHED -> HEDGING -> COMPLETE | CLOSED_OUT | ESCALATED
                                  \\-> CANCELLED (leg 1 rejected)

Safety rules (PR #2 review, findings 1 & 3):
- Either leg may partially fill. The *matched* quantity becomes a paper
  position; the *residual* on whichever leg over-filled is hedged by
  reversing that leg (correct market, opposite side, positive quantity).
- A pair is only COMPLETE/CLOSED_OUT when the residual unhedged quantity
  is zero. Otherwise it is ESCALATED with `residual_unhedged_qty` recorded
  — exposure is never silently dropped.
- Recovery is explicit and controlled: `recover_unmatched` re-attempts the
  hedge for the recorded residual only (no blind re-execution of legs).
- Scenario B (short spot / long perp) requires verified spot-borrowing
  capability (`allow_short_spot=True`); default is blocked.
- Unknown scenarios and non-positive quantities are rejected.
- A repeated client_order_id returns the original result (idempotent).
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field

from .calculations import CostAssumptions, OrderBook
from .paper import PaperAccount, PaperFill, PaperPosition, _new_id

ALLOWED_SCENARIOS = {"A_LONG_SPOT_SHORT_PERP", "B_SHORT_SPOT_LONG_PERP"}
_EPS = 1e-9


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
    # Residual (unmatched) tracking — leg1_qty - leg2_qty, signed.
    unmatched_qty: float = 0.0
    residual_unhedged_qty: float = 0.0
    hedge_market: str | None = None     # market of the over-filled leg
    hedge_side: str | None = None       # opposite side to execute for the hedge
    hedge_attempts: int = 0
    # Phase 4N (P1-B): True only for the call that genuinely created this
    # pair. Idempotent replays (same client_order_id, in-process or after
    # restart) flip it to False, so callers apply create-only side effects
    # (e.g. risk-counter increments) exactly once per pair.
    created: bool = True


class OMS:
    def __init__(self, account: PaperAccount):
        self.account = account
        self.pairs: dict[str, PairOrder] = {}
        self._by_client_id: dict[str, PairOrder] = {}
        # Phase 4N.1: serializes pair creation/hedging. The client_order_id
        # check-then-register sequence in execute_pair is not atomic without
        # it — concurrent duplicates could each create a PairOrder/position
        # and each fire create-only side effects (risk counters).
        self._lock = threading.RLock()

    @property
    def lock(self) -> threading.RLock:
        """Reentrant lock guarding pair execution + caller side effects."""
        return self._lock

    # --- helpers -------------------------------------------------------------
    def _open_position(self, pair: PairOrder, m1: str, s1: str, s2: str,
                       matched_qty: float, leg1: PaperFill, leg2: PaperFill,
                       now_ms: int) -> PaperPosition:
        # Full leg fees (not pro-rated): any residual is hedged/flattened as
        # part of this same pair trade, so all of the pair's entry-side fees
        # belong to the position's realized outcome at close. Together with
        # the hedge fee added in _attempt_hedge this makes
        # position.entry_fees_usd == total fees charged for the pair.
        fees = leg1.fee_usd + leg2.fee_usd
        position = PaperPosition(
            position_id=_new_id("pos"), symbol=pair.symbol, scenario=pair.scenario,
            qty=matched_qty,
            spot_side=s1 if m1 == "spot" else s2,
            perp_side=s2 if m1 == "spot" else s1,
            spot_entry_price=leg1.avg_price if m1 == "spot" else leg2.avg_price,
            perp_entry_price=leg1.avg_price if m1 == "perp" else leg2.avg_price,
            entry_fees_usd=fees, opened_at_ms=now_ms)
        self.account.positions.append(position)
        pair.position = position
        return position

    def _attempt_hedge(self, pair: PairOrder, residual_qty: float,
                       spot_book: OrderBook, perp_book: OrderBook,
                       costs: CostAssumptions) -> PaperFill | None:
        """Reverse the over-filled leg for `residual_qty` (>0). Never negative."""
        if residual_qty <= _EPS or pair.hedge_market is None or pair.hedge_side is None:
            return None
        pair.hedge_attempts += 1
        book = spot_book if pair.hedge_market == "spot" else perp_book
        fill = self.account.simulate_leg(
            f"{pair.client_order_id}:hedge:{pair.hedge_attempts}", pair.symbol,
            pair.hedge_market, pair.hedge_side, residual_qty, book, costs)
        pair.hedge_fill = fill
        # Attribute the hedge fee to the matched position (if any) so closing
        # realizes it together with the entry fees. The fee itself was
        # deducted from balance exactly once inside simulate_leg.
        if pair.position is not None and fill is not None:
            pair.position.entry_fees_usd += fill.fee_usd
        return fill

    def _settle_state(self, pair: PairOrder, residual_qty: float) -> PairOrder:
        hedge_qty = pair.hedge_fill.qty_filled if pair.hedge_fill else 0.0
        pair.residual_unhedged_qty = max(0.0, abs(residual_qty) - hedge_qty)
        if pair.residual_unhedged_qty <= _EPS:
            if pair.position is not None:
                pair.state = "COMPLETE"
                pair.notes.append("Residual fully hedged; matched quantity held as position.")
            else:
                pair.state = "CLOSED_OUT"
                pair.notes.append("Hedge filled; net exposure flattened. No position opened.")
        else:
            pair.state = "ESCALATED"
            pair.notes.append(
                f"Hedge filled {hedge_qty} of {abs(residual_qty)}; "
                f"{pair.residual_unhedged_qty:.6f} {pair.symbol} remains UNHEDGED — "
                "escalated to operator / emergency risk handling. Use recover_unmatched().")
        return pair

    # --- execution -------------------------------------------------------------
    def execute_pair(self, *, client_order_id: str, symbol: str, scenario: str,
                     qty: float, spot_book: OrderBook, perp_book: OrderBook,
                     costs: CostAssumptions | None = None,
                     now_ms: int = 0, allow_short_spot: bool = False) -> PairOrder:
        with self._lock:
            return self._execute_pair_impl(
                client_order_id=client_order_id, symbol=symbol, scenario=scenario,
                qty=qty, spot_book=spot_book, perp_book=perp_book,
                costs=costs, now_ms=now_ms, allow_short_spot=allow_short_spot)

    def _execute_pair_impl(self, *, client_order_id: str, symbol: str, scenario: str,
                     qty: float, spot_book: OrderBook, perp_book: OrderBook,
                     costs: CostAssumptions | None = None,
                     now_ms: int = 0, allow_short_spot: bool = False) -> PairOrder:
        if client_order_id in self._by_client_id:  # idempotency / duplicate protection
            existing = self._by_client_id[client_order_id]
            existing.created = False  # replay: no create-only side effects may re-fire
            return existing
        if scenario not in ALLOWED_SCENARIOS:
            raise ValueError(f"Unknown scenario {scenario!r}; allowed: {sorted(ALLOWED_SCENARIOS)}")
        if scenario == "B_SHORT_SPOT_LONG_PERP" and not allow_short_spot:
            raise PermissionError(
                "Scenario B (short spot) blocked: spot borrowing not verified for this adapter.")
        if qty <= 0:
            raise ValueError("qty must be positive")
        costs = costs or CostAssumptions()
        pair = PairOrder(pair_id=_new_id("pair"), client_order_id=client_order_id,
                         symbol=symbol, scenario=scenario)
        self.pairs[pair.pair_id] = pair
        self._by_client_id[client_order_id] = pair

        if scenario == "B_SHORT_SPOT_LONG_PERP":
            leg_defs = [("spot", "SELL"), ("perp", "BUY")]
        else:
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
        residual = pair.leg1.qty_filled - pair.leg2.qty_filled  # signed; + = leg1 over-filled
        pair.unmatched_qty = residual

        if (pair.leg1.status == "FILLED" and pair.leg2.status == "FILLED"
                and matched_qty >= qty - 1e-12):
            self._open_position(pair, m1, s1, s2, matched_qty, pair.leg1, pair.leg2, now_ms)
            pair.state = "COMPLETE"
            return pair

        # --- partial / failed leg: matched portion + controlled residual hedge ---
        pair.state = "UNMATCHED"
        pair.notes.append(
            f"Leg fills: leg1 {pair.leg1.status} {pair.leg1.qty_filled}, "
            f"leg2 {pair.leg2.status} {pair.leg2.qty_filled} of {qty} requested; "
            f"matched {matched_qty:.6f}, signed residual {residual:.6f} {symbol}.")
        if matched_qty > _EPS:
            self._open_position(pair, m1, s1, s2, matched_qty, pair.leg1, pair.leg2, now_ms)

        if abs(residual) > _EPS:
            # Hedge whichever leg over-filled, reversing that leg's side.
            if residual > 0:
                pair.hedge_market, over_side = m1, s1
            else:
                pair.hedge_market, over_side = m2, s2
            pair.hedge_side = "SELL" if over_side == "BUY" else "BUY"
            pair.state = "HEDGING"
            self._attempt_hedge(pair, abs(residual), spot_book, perp_book, costs)
        return self._settle_state(pair, residual)

    def recover_unmatched(self, pair_id: str, *, spot_book: OrderBook,
                          perp_book: OrderBook,
                          costs: CostAssumptions | None = None) -> PairOrder:
        with self._lock:
            return self._recover_unmatched_impl(
                pair_id, spot_book=spot_book, perp_book=perp_book, costs=costs)

    def _recover_unmatched_impl(self, pair_id: str, *, spot_book: OrderBook,
                          perp_book: OrderBook,
                          costs: CostAssumptions | None = None) -> PairOrder:
        """Controlled recovery: re-attempt hedge for the recorded residual only.

        Only valid for ESCALATED pairs. Legs are never re-executed and no
        blind retry occurs — each recovery attempt gets a new hedge order id.
        """
        pair = self.pairs.get(pair_id)
        if pair is None:
            raise KeyError(f"Unknown pair_id {pair_id!r}")
        if pair.state != "ESCALATED":
            return pair
        costs = costs or CostAssumptions()
        remaining = pair.residual_unhedged_qty
        # Prior hedge attempts already filled part; hedge only what remains.
        self._attempt_hedge(pair, remaining, spot_book, perp_book, costs)
        pair.residual_unhedged_qty = max(
            0.0, remaining - (pair.hedge_fill.qty_filled if pair.hedge_fill else 0.0))
        pair.notes.append(
            f"Recovery attempt {pair.hedge_attempts}: hedged "
            f"{pair.hedge_fill.qty_filled if pair.hedge_fill else 0.0} more; "
            f"residual now {pair.residual_unhedged_qty:.6f}.")
        if pair.residual_unhedged_qty <= _EPS:
            pair.state = "COMPLETE" if pair.position is not None else "CLOSED_OUT"
            pair.notes.append("Recovery hedge completed; exposure resolved.")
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
            "unhedged_pairs": [
                {"pair_id": p.pair_id, "residual_unhedged_qty": p.residual_unhedged_qty}
                for p in self.pairs.values() if p.residual_unhedged_qty > _EPS
            ],
        }
