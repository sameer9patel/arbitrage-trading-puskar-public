"""Regression tests for the three accounting defects found in the
independent audit of d7b95f1:

1. Entry fees were tracked but never deducted from balance / realized PnL.
2. Exit fees for both legs were priced off sell_price (wrong leg's price).
3. Funding settlements were not idempotent (duplicate call double-credited).

Expected values below are computed independently of the implementation.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fastapi.testclient import TestClient

from app import main as main_mod
from app.calculations import BookLevel, CostAssumptions, OrderBook, evaluate
from app.oms import OMS
from app.paper import PaperAccount


def book(symbol, bids, asks):
    return OrderBook(symbol, [BookLevel(p, q) for p, q in bids], [BookLevel(p, q) for p, q in asks])


SPOT = book("BTCUSDT", [(99_900, 5)], [(100_000, 5)])
PERP = book("BTCUSDT", [(100_500, 5)], [(100_600, 5)])
FEES = CostAssumptions().fees


# --- 1. Entry-fee accounting ---------------------------------------------------

def test_entry_fees_deducted_from_balance_exactly_once():
    acct = PaperAccount(balance_usd=100_000)
    oms = OMS(acct)
    pair = oms.execute_pair(client_order_id="ef1", symbol="BTCUSDT",
                            scenario="A_LONG_SPOT_SHORT_PERP", qty=0.1,
                            spot_book=SPOT, perp_book=PERP)
    assert pair.state == "COMPLETE"
    # Independently: leg fees on executed notionals (incl. 2bps slippage).
    assert acct.fees_paid_usd == pytest.approx(pair.leg1.fee_usd + pair.leg2.fee_usd)
    assert pair.position.entry_fees_usd == pytest.approx(acct.fees_paid_usd)
    assert acct.balance_usd == pytest.approx(100_000 - acct.fees_paid_usd)
    # Duplicate execution (retry) must NOT re-charge.
    bal, fees = acct.balance_usd, acct.fees_paid_usd
    again = oms.execute_pair(client_order_id="ef1", symbol="BTCUSDT",
                             scenario="A_LONG_SPOT_SHORT_PERP", qty=0.1,
                             spot_book=SPOT, perp_book=PERP)
    assert again.pair_id == pair.pair_id
    assert acct.balance_usd == bal and acct.fees_paid_usd == fees


def test_partial_fill_fees_charged_once_on_filled_qty_incl_hedge():
    thin_spot = book("BTCUSDT", [(99_900, 5)], [(100_000, 0.01)])
    acct = PaperAccount(balance_usd=100_000)
    oms = OMS(acct)
    pair = oms.execute_pair(client_order_id="ef2", symbol="BTCUSDT",
                            scenario="A_LONG_SPOT_SHORT_PERP", qty=0.1,
                            spot_book=thin_spot, perp_book=PERP)
    assert pair.state == "COMPLETE"  # matched 0.01 + residual hedge 0.09
    # Every fill (leg1 partial, leg2 full, hedge) charged exactly once:
    assert acct.balance_usd == pytest.approx(100_000 - acct.fees_paid_usd)
    assert acct.fees_paid_usd == pytest.approx(
        pair.leg1.fee_usd + pair.leg2.fee_usd + pair.hedge_fill.fee_usd)
    # Position entry_fees = matched pro-rated legs + hedge fee.
    assert pair.position.entry_fees_usd == pytest.approx(acct.fees_paid_usd)


def test_round_trip_balance_equals_net_pnl_and_realized_includes_entry_fees():
    acct = PaperAccount(balance_usd=100_000)
    oms = OMS(acct)
    pair = oms.execute_pair(client_order_id="ef3", symbol="BTCUSDT",
                            scenario="A_LONG_SPOT_SHORT_PERP", qty=0.1,
                            spot_book=SPOT, perp_book=PERP)
    entry_fees = pair.position.entry_fees_usd
    result = acct.close_position(pair.position, SPOT, PERP)
    # No funding: balance delta == net PnL == realized delta, and both
    # charge entry AND exit fees (the pre-fix code omitted entry fees).
    assert acct.balance_usd == pytest.approx(100_000 + result["net_pnl_usd"])
    assert acct.realized_pnl_usd == pytest.approx(result["net_pnl_usd"])
    assert result["entry_fees_usd"] == pytest.approx(entry_fees)
    assert result["net_pnl_usd"] == pytest.approx(
        result["spot_pnl_usd"] + result["perp_pnl_usd"] - entry_fees - result["exit_fees_usd"])
    # Second close: still a no-op for balance/fees (no double charge).
    bal = acct.balance_usd
    acct.close_position(pair.position, SPOT, PERP)
    assert acct.balance_usd == bal


# --- 2. Exit-fee pricing ---------------------------------------------------------

def test_exit_fees_scenario_a_five_percent_premium():
    # Spot ~100, perp ~105 (5% premium), deep books.
    spot = book("BTCUSDT", [(100.0, 1000)], [(100.1, 1000)])
    perp = book("BTCUSDT", [(105.0, 1000)], [(105.1, 1000)])
    opp = evaluate("BTCUSDT", spot, perp, notional_usd=10_000, funding_rate=0.0)
    assert opp is not None and opp.scenario == "A_LONG_SPOT_SHORT_PERP"
    qty = 10_000 / ((100.0 + 105.0) / 2)
    assert opp.executable_qty == pytest.approx(qty)
    # Correct: spot leg at spot mid, perp leg at perp mid.
    expected_exit = qty * (100.05 * FEES.spot_taker + 105.05 * FEES.perp_taker)
    assert opp.exit_fees_usd == pytest.approx(expected_exit)
    # Old (buggy) value priced BOTH legs at perp bid 105.0:
    old_exit = 105.0 * qty * (FEES.spot_taker + FEES.perp_taker)
    assert opp.exit_fees_usd != pytest.approx(old_exit)
    # Net/break-even are built from the corrected exit fees (identity).
    expected_net = (opp.gross_spread_usd - opp.entry_fees_usd - opp.exit_fees_usd
                    - opp.slippage_usd - opp.borrow_cost_usd - opp.financing_cost_usd
                    + opp.funding_income_usd)
    assert opp.net_expected_profit_usd == pytest.approx(expected_net)


def test_exit_fees_scenario_b_perp_discount_and_funding_price():
    # Spot ~105, perp ~100 (perp discount): B is the profitable direction.
    spot = book("BTCUSDT", [(105.0, 1000)], [(105.1, 1000)])
    perp = book("BTCUSDT", [(100.0, 1000)], [(100.1, 1000)])
    opp = evaluate("BTCUSDT", spot, perp, notional_usd=10_000, funding_rate=-0.001,
                   settlements_held=1, allow_short_spot=True)
    assert opp is not None and opp.scenario == "B_SHORT_SPOT_LONG_PERP"
    qty = 10_000 / ((105.0 + 100.0) / 2)
    assert opp.executable_qty == pytest.approx(qty)
    # Spot leg at spot mid (105.05), perp leg at perp mid (100.05).
    expected_exit = qty * (105.05 * FEES.spot_taker + 100.05 * FEES.perp_taker)
    assert opp.exit_fees_usd == pytest.approx(expected_exit)
    old_exit = 105.0 * qty * (FEES.spot_taker + FEES.perp_taker)  # both legs at spot sell price
    assert opp.exit_fees_usd != pytest.approx(old_exit)
    # Long perp RECEIVES when funding rate < 0, priced at the perp price
    # actually bought (ask 100.1), not the spot short price (105.0).
    assert opp.funding_income_usd == pytest.approx(0.001 * 100.1 * qty)


# --- 3. Funding idempotency -------------------------------------------------------

def test_funding_duplicate_settlement_id_is_ignored():
    acct = PaperAccount(balance_usd=100_000)
    oms = OMS(acct)
    pair = oms.execute_pair(client_order_id="f1", symbol="BTCUSDT",
                            scenario="A_LONG_SPOT_SHORT_PERP", qty=0.1,
                            spot_book=SPOT, perp_book=PERP)
    first = acct.apply_funding(pair.position, 0.001, 100_500, settlement_id="settle-1")
    assert first > 0
    bal, cum = acct.balance_usd, pair.position.funding_received_usd
    dup = acct.apply_funding(pair.position, 0.001, 100_500, settlement_id="settle-1")
    assert dup == 0.0
    assert acct.balance_usd == bal
    assert pair.position.funding_received_usd == cum
    assert acct.funding_received_usd == cum
    # A DIFFERENT settlement id applies normally.
    second = acct.apply_funding(pair.position, 0.001, 100_500, settlement_id="settle-2")
    assert second == pytest.approx(first)
    # Close: funding counted exactly twice total (settle-1 + settle-2), and
    # balance delta over the whole life equals reported net PnL.
    result = acct.close_position(pair.position, SPOT, PERP)
    assert result["funding_received_usd"] == pytest.approx(2 * first)
    assert acct.balance_usd == pytest.approx(100_000 + result["net_pnl_usd"])


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    main_mod.account.positions.clear()
    main_mod.account.fills.clear()
    main_mod.account._orders.clear()
    main_mod.account._funding_settlements.clear()
    main_mod.account.balance_usd = 100_000.0
    main_mod.account.realized_pnl_usd = 0.0
    main_mod.account.funding_received_usd = 0.0
    main_mod.account.fees_paid_usd = 0.0
    main_mod.oms.pairs.clear()
    main_mod.oms._by_client_id.clear()
    main_mod.risk.kill_switch = False
    main_mod.risk.realized_pnl_today_usd = 0.0
    main_mod.risk.open_positions = 0
    main_mod.risk.allocated_capital_usd = 0.0
    main_mod.risk.unhedged_exposure_usd = 0.0
    monkeypatch.setattr(main_mod.settings, "admin_token", "")
    monkeypatch.setattr(main_mod.settings, "environment", "development")
    monkeypatch.setattr(main_mod.adapter, "fetch_book",
                        lambda s, market, limit=20: SPOT if market == "spot" else PERP)
    yield


@pytest.fixture()
def client():
    with TestClient(main_mod.app) as c:
        yield c


def test_funding_endpoint_duplicate_request_is_noop(client):
    r = client.post("/api/paper/orders/pair", json={
        "client_order_id": "fapi1", "symbol": "BTCUSDT", "notional_usd": 5000,
        "scenario": "A_LONG_SPOT_SHORT_PERP"})
    assert r.status_code == 200
    pos_id = r.json()["position"]["position_id"]
    payload = {"funding_rate": 0.001, "perp_price": 100_500, "settlement_id": "ts-123"}
    first = client.post(f"/api/paper/positions/{pos_id}/funding", json=payload)
    assert first.status_code == 200 and first.json()["duplicate"] is False
    assert first.json()["funding_received_usd"] > 0
    bal, cum = main_mod.account.balance_usd, main_mod.account.funding_received_usd
    dup = client.post(f"/api/paper/positions/{pos_id}/funding", json=payload)
    assert dup.json()["duplicate"] is True and dup.json()["funding_received_usd"] == 0.0
    assert main_mod.account.balance_usd == bal
    assert main_mod.account.funding_received_usd == cum
    # settlement_id is now MANDATORY (no rate/price-derived fallback):
    # a request without one is rejected 422 and credits nothing.
    p2 = {"funding_rate": 0.002, "perp_price": 100_500}
    missing = client.post(f"/api/paper/positions/{pos_id}/funding", json=p2)
    assert missing.status_code == 422
    assert main_mod.account.balance_usd == bal and main_mod.account.funding_received_usd == cum
    # Same rate/price with a NEW explicit settlement id is a genuine new
    # settlement and IS credited; resubmitting that id is a duplicate.
    p2["settlement_id"] = "ts-124"
    a = client.post(f"/api/paper/positions/{pos_id}/funding", json=p2)
    b = client.post(f"/api/paper/positions/{pos_id}/funding", json=p2)
    assert a.json()["duplicate"] is False and a.json()["funding_received_usd"] > 0
    assert b.json()["duplicate"] is True and b.json()["funding_received_usd"] == 0.0
    # Close: daily risk PnL reflects each settlement exactly once.
    closed = client.post(f"/api/paper/positions/{pos_id}/close")
    assert closed.json()["already_closed"] is False
    assert main_mod.risk.realized_pnl_today_usd == pytest.approx(closed.json()["net_pnl_usd"])
