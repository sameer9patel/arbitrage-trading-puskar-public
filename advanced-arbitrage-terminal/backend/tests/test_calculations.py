import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.calculations import BookLevel, CostAssumptions, OrderBook, evaluate, vwap_fill


def book(symbol, bids, asks):
    return OrderBook(symbol, [BookLevel(p, q) for p, q in bids], [BookLevel(p, q) for p, q in asks])


def test_vwap_walks_depth_not_top_of_book():
    levels = [BookLevel(100, 1), BookLevel(101, 1), BookLevel(102, 10)]
    avg, filled = vwap_fill(levels, 2.5)
    assert filled == 2.5
    assert abs(avg - (100 + 101 + 51) / 2.5) < 1e-9


def test_scenario_a_net_profit_subtracts_all_costs_and_adds_funding():
    spot = book("BTCUSDT", [(99_900, 1.0)], [(100_000, 1.0)])
    perp = book("BTCUSDT", [(100_500, 1.0)], [(100_600, 1.0)])
    opp = evaluate("BTCUSDT", spot, perp, notional_usd=100_000, funding_rate=0.0001, settlements_held=1)
    assert opp is not None and opp.scenario == "A_LONG_SPOT_SHORT_PERP"
    expected = (opp.gross_spread_usd - opp.entry_fees_usd - opp.exit_fees_usd
                - opp.slippage_usd - opp.borrow_cost_usd - opp.financing_cost_usd + opp.funding_income_usd)
    assert abs(opp.net_expected_profit_usd - expected) < 1e-6
    assert opp.funding_income_usd > 0  # short perp receives when funding positive
    assert opp.break_even_spread_bps > 0


def test_negative_funding_pays_short_perp_in_scenario_a():
    spot = book("ETHUSDT", [(2999, 10)], [(3000, 10)])
    perp = book("ETHUSDT", [(3005, 10)], [(3006, 10)])
    opp = evaluate("ETHUSDT", spot, perp, notional_usd=30_000, funding_rate=-0.001)
    assert opp is not None and opp.funding_income_usd < 0


def test_scenario_b_blocked_without_borrow_support():
    spot = book("ETHUSDT", [(3004, 10)], [(3005, 10)])
    perp = book("ETHUSDT", [(3000, 10)], [(3001, 10)])
    opp = evaluate("ETHUSDT", spot, perp, notional_usd=30_000, funding_rate=-0.001, allow_short_spot=False)
    # Only scenario A can be returned; B (the profitable direction here) must not appear.
    assert opp is None or opp.scenario.startswith("A_")


def test_empty_book_returns_none():
    assert evaluate("BTCUSDT", OrderBook("BTCUSDT"), OrderBook("BTCUSDT"),
                    notional_usd=1000, funding_rate=0) is None
