import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.backtest import Bar, run_backtest
from app.exchange_adapters import (
    BinancePublicAdapter, Capabilities, parse_binance_depth, parse_binance_funding, parse_bybit_tickers,
)


def test_backtest_convergence_trade_accounts_fees_and_funding():
    bars = [
        Bar(0, 100.0, 101.0, 0.0),          # 100 bps perp premium -> enter
        Bar(1, 100.0, 100.9, 0.001),        # funding (+0.1%) to short
        Bar(2, 100.0, 100.05, 0.0),         # converged -> exit
        Bar(3, 100.0, 100.0, 0.0),
    ]
    r = run_backtest(bars, notional_usd=10_000, entry_spread_bps=15, exit_spread_bps=10)
    assert r.trades == 1
    assert r.fees_usd > 0 and r.funding_income_usd > 0
    assert r.price_kind == "mid" and "simulation" in r.disclaimer.lower()


def test_binance_normalisation_sorts_book_and_funding_sign():
    payload = {"bids": [["99", "1"], ["100", "2"]], "asks": [["102", "1"], ["101", "3"]]}
    book = parse_binance_depth(payload, "BTCUSDT")
    assert book.best_bid == 100 and book.best_ask == 101
    f = parse_binance_funding({"lastFundingRate": "-0.0005", "nextFundingTime": 123}, "BTCUSDT")
    assert f.rate == -0.0005 and f.next_settlement_ms == 123


def test_bybit_top_of_book_parse():
    result = {"list": [{"bid1Price": "100", "ask1Price": "101", "bid1Size": "2",
                        "ask1Size": "3", "fundingRate": "0.0001", "nextFundingTime": "999"}]}
    book, funding = parse_bybit_tickers(result, "BTCUSDT")
    assert book.best_bid == 100 and funding.rate == 0.0001


def test_adapters_declare_capabilities_and_refuse_live_orders():
    a = BinancePublicAdapter(http_get=lambda url, params: {})
    assert a.capabilities.perpetual_futures and a.capabilities.funding_rates
    assert a.capabilities.spot_borrowing is False       # scenario B stays off
    assert a.capabilities.order_placement is False
    try:
        a.place_live_order()
        raise AssertionError("live order must be refused")
    except RuntimeError:
        pass
    assert Capabilities().order_placement is False
