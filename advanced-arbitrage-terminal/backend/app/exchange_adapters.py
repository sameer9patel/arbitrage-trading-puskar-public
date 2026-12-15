"""Standardised exchange adapters. Public market data only in this build.

Every adapter declares capabilities explicitly; nothing is assumed.
No adapter here can place a live order: `place_live_order` always raises.
Paper execution goes through app.paper / app.oms, never through an exchange.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .calculations import BookLevel, OrderBook


@dataclass(frozen=True)
class Capabilities:
    spot: bool = False
    perpetual_futures: bool = False
    funding_rates: bool = False
    margin_trading: bool = False
    spot_borrowing: bool = False
    order_book: bool = False
    websocket: bool = False
    order_placement: bool = False   # stays False until a separately authorised live release
    position_monitoring: bool = False


@dataclass
class FundingInfo:
    symbol: str
    rate: float                    # per interval, signed (longs pay when > 0)
    next_settlement_ms: int = 0
    interval_hours: float = 8.0
    predicted_rate: float | None = None  # prediction, never treated as guaranteed


class MarketDataAdapter(Protocol):
    name: str
    capabilities: Capabilities

    def fetch_book(self, symbol: str, market: str, limit: int = 20) -> OrderBook: ...
    def fetch_funding(self, symbol: str) -> FundingInfo: ...


def _book(symbol: str, bids, asks) -> OrderBook:
    def levels(rows):
        out = []
        for price, qty in rows:
            p, q = float(price), float(qty)
            if p > 0 and q > 0:
                out.append(BookLevel(p, q))
        return out
    b = sorted(levels(bids), key=lambda x: -x.price)
    a = sorted(levels(asks), key=lambda x: x.price)
    return OrderBook(symbol=symbol, bids=b, asks=a)


def _stamp_receipt(book: OrderBook) -> OrderBook:
    """Stamp local receipt time when the payload carries no book timestamp
    (Binance REST depth has none). REST books are fetched on demand, so
    receipt time is the honest freshness reference; parsers stay pure."""
    if book.ts_ms <= 0:
        import time
        book.ts_ms = int(time.time() * 1000)
    return book


def parse_binance_depth(payload: dict, symbol: str) -> OrderBook:
    return _book(symbol, payload.get("bids", []), payload.get("asks", []))


def parse_binance_funding(payload: dict, symbol: str) -> FundingInfo:
    return FundingInfo(
        symbol=symbol,
        rate=float(payload.get("lastFundingRate", 0.0)),
        next_settlement_ms=int(payload.get("nextFundingTime", 0)),
        predicted_rate=None,
    )


def parse_bybit_tickers(payload_result: dict, symbol: str) -> tuple[OrderBook | None, FundingInfo | None]:
    """Bybit v5 tickers carry best bid/ask + funding in one payload (top-of-book only).

    Returns a 1-level book; callers must not treat it as full depth.
    """
    items = payload_result.get("list", [])
    if not items:
        return None, None
    t = items[0]
    bid, ask = float(t.get("bid1Price", 0) or 0), float(t.get("ask1Price", 0) or 0)
    bq, aq = float(t.get("bid1Size", 0) or 0), float(t.get("ask1Size", 0) or 0)
    book = None
    if bid > 0 and ask > 0:
        book = OrderBook(symbol=symbol, bids=[BookLevel(bid, bq)], asks=[BookLevel(ask, aq)])
    funding = None
    if t.get("fundingRate") not in (None, ""):
        funding = FundingInfo(symbol=symbol, rate=float(t["fundingRate"]),
                              next_settlement_ms=int(t.get("nextFundingTime", 0) or 0))
    return book, funding


class BinancePublicAdapter:
    """Public REST market data (no keys, no order placement)."""
    name = "binance"
    capabilities = Capabilities(spot=True, perpetual_futures=True, funding_rates=True,
                                  order_book=True, websocket=True)

    def __init__(self, http_get=None):
        # http_get(url, params) -> dict ; injectable for tests, defaults to requests.
        self._get = http_get or self._default_get

    @staticmethod
    def _default_get(url, params):
        import requests  # local import: pure-calculation tests stay dependency-free
        r = requests.get(url, params=params, timeout=5)
        r.raise_for_status()
        return r.json()

    def fetch_book(self, symbol: str, market: str, limit: int = 20) -> OrderBook:
        base = "https://fapi.binance.com" if market == "perp" else "https://api.binance.com"
        path = "/fapi/v1/depth" if market == "perp" else "/api/v3/depth"
        book = parse_binance_depth(self._get(base + path, {"symbol": symbol, "limit": limit}), symbol)
        return _stamp_receipt(book)

    def fetch_funding(self, symbol: str) -> FundingInfo:
        data = self._get("https://fapi.binance.com/fapi/v1/premiumIndex", {"symbol": symbol})
        return parse_binance_funding(data if isinstance(data, dict) else {}, symbol)

    def place_live_order(self, *args, **kwargs):
        raise RuntimeError("Live order placement is disabled in this build (PAPER only).")


class BybitPublicAdapter:
    name = "bybit"
    capabilities = Capabilities(spot=True, perpetual_futures=True, funding_rates=True,
                                  order_book=True, websocket=True)

    def __init__(self, http_get=None):
        self._get = http_get or self._default_get

    @staticmethod
    def _default_get(url, params):
        import requests
        r = requests.get(url, params=params, timeout=5)
        r.raise_for_status()
        return r.json()

    def fetch_book(self, symbol: str, market: str, limit: int = 20) -> OrderBook:
        category = "linear" if market == "perp" else "spot"
        data = self._get("https://api.bybit.com/v5/market/tickers",
                         {"category": category, "symbol": symbol})
        book, _ = parse_bybit_tickers(data.get("result", {}), symbol)
        if book is None:
            raise ValueError(f"Bybit returned no usable book for {symbol}")
        return _stamp_receipt(book)

    def fetch_funding(self, symbol: str) -> FundingInfo:
        data = self._get("https://api.bybit.com/v5/market/tickers",
                         {"category": "linear", "symbol": symbol})
        _, funding = parse_bybit_tickers(data.get("result", {}), symbol)
        if funding is None:
            raise ValueError(f"Bybit returned no funding for {symbol}")
        return funding

    def place_live_order(self, *args, **kwargs):
        raise RuntimeError("Live order placement is disabled in this build (PAPER only).")


@dataclass(frozen=True)
class DeclaredOnlyAdapter:
    """Exchanges referenced for future work. Capabilities are declared, not assumed,
    and no data/order methods are enabled until an adapter is implemented + tested."""
    name: str
    capabilities: Capabilities


# CoinDCX / Delta are used by the *existing* Pushkar engine; AAT must use separate
# credentials and its own adapters. Until implemented here they declare spot/perp
# market data intent only, with borrowing/order placement explicitly off.
FUTURE_ADAPTERS = [
    DeclaredOnlyAdapter("coindcx", Capabilities(spot=True, order_book=True)),
    DeclaredOnlyAdapter("delta", Capabilities(spot=True, perpetual_futures=True, order_book=True)),
]


def allow_short_spot(adapter_name: str) -> bool:
    """Scenario B needs verified margin/borrow support. Conservative default: False."""
    return False
