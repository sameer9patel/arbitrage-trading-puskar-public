import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.calculations import BookLevel, OrderBook
from app.oms import OMS
from app.paper import PaperAccount
from app.risk import RiskState


def book(symbol, bids, asks):
    return OrderBook(symbol, [BookLevel(p, q) for p, q in bids], [BookLevel(p, q) for p, q in asks])


SPOT = book("BTCUSDT", [(99_900, 5)], [(100_000, 5)])
PERP = book("BTCUSDT", [(100_500, 5)], [(100_600, 5)])


def test_paper_pair_opens_and_closes_with_fees_and_funding():
    acct = PaperAccount(balance_usd=100_000)
    oms = OMS(acct)
    pair = oms.execute_pair(client_order_id="t1", symbol="BTCUSDT",
                            scenario="A_LONG_SPOT_SHORT_PERP", qty=0.1,
                            spot_book=SPOT, perp_book=PERP)
    assert pair.state == "COMPLETE" and pair.position is not None
    acct.apply_funding(pair.position, funding_rate=0.0001, perp_price=100_500)
    assert pair.position.funding_received_usd > 0  # short perp receives
    result = acct.close_position(pair.position, SPOT, PERP)
    assert "net_pnl_usd" in result and acct.fees_paid_usd > 0
    assert oms.reconcile()["consistent"] is True


def test_duplicate_client_order_id_is_idempotent():
    acct = PaperAccount()
    oms = OMS(acct)
    a = oms.execute_pair(client_order_id="dup", symbol="BTCUSDT", scenario="A_LONG_SPOT_SHORT_PERP",
                         qty=0.1, spot_book=SPOT, perp_book=PERP)
    b = oms.execute_pair(client_order_id="dup", symbol="BTCUSDT", scenario="A_LONG_SPOT_SHORT_PERP",
                         qty=0.1, spot_book=SPOT, perp_book=PERP)
    assert a.pair_id == b.pair_id and len(acct.positions) == 1


def test_failed_second_leg_triggers_controlled_hedge_not_blind_retry():
    # PR #2 finding 1 fix: partial leg 2 now opens a position for the MATCHED
    # quantity only (0.01) and hedges the residual (0.09) — never naked,
    # never silently dropped. (Previously: no position, residual-only hedge,
    # matched legs orphaned.)
    thin_perp = book("BTCUSDT", [(100_500, 0.01)], [(100_600, 0.01)])  # only 0.01 depth
    acct = PaperAccount()
    oms = OMS(acct)
    pair = oms.execute_pair(client_order_id="partial", symbol="BTCUSDT",
                            scenario="A_LONG_SPOT_SHORT_PERP", qty=0.1,
                            spot_book=SPOT, perp_book=thin_perp)
    assert pair.state == "COMPLETE"          # residual fully hedged
    assert pair.hedge_fill is not None and pair.hedge_fill.qty_filled > 0.09 - 1e-9
    assert pair.position is not None and abs(pair.position.qty - 0.01) < 1e-9
    assert pair.residual_unhedged_qty <= 1e-9


def test_risk_blocks_and_daily_loss_circuit_breaker_trips():
    risk = RiskState()
    ok, reasons = risk.check_new_trade(notional_usd=999_999, book_depth_usd=10, slippage_bps=99)
    assert not ok and len(reasons) >= 3
    risk.record_realized_pnl(-10_000)
    assert risk.daily_loss_circuit_breaker_tripped
    ok2, _ = risk.check_new_trade(notional_usd=100, book_depth_usd=10_000, slippage_bps=1)
    assert not ok2
    risk.trip_kill_switch()
    assert risk.kill_switch
