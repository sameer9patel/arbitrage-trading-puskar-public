"""Regression tests: order-book freshness gate (LOW hardening).

Contract: with a configured max book age, scanner/evaluation rejects
books that are stale (age > limit), missing timestamps (ts_ms <= 0 —
freshness cannot be proven), or clock-anomalous (timestamp far in the
future). Boundary age == limit is fresh. Live REST adapters stamp
receipt time in fetch_book so on-demand REST books pass honestly.
Gate disabled when max_book_age_ms is None/<=0 or now_ms is omitted
(backward compatible with direct/unit-test evaluate() callers).
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fastapi.testclient import TestClient

from app import main as main_mod
from app.calculations import BookLevel, OrderBook, book_is_stale, evaluate
from app.exchange_adapters import BinancePublicAdapter, BybitPublicAdapter

NOW = 1_700_000_000_000
MAX_AGE = 30_000


def book(symbol, ts_ms, bids, asks):
    b = OrderBook(symbol, [BookLevel(p, q) for p, q in bids],
                  [BookLevel(p, q) for p, q in asks])
    b.ts_ms = ts_ms
    return b


def spot(ts):
    return book("BTCUSDT", ts, [(99_900, 5)], [(100_000, 5)])


def perp(ts):
    return book("BTCUSDT", ts, [(100_500, 5)], [(100_600, 5)])


def ev(s, p, **kw):
    kw.setdefault("max_book_age_ms", MAX_AGE)
    kw.setdefault("now_ms", NOW)
    return evaluate("BTCUSDT", s, p, notional_usd=10_000, funding_rate=0.0001, **kw)


# --- evaluate() gate ------------------------------------------------------------

def test_fresh_books_accepted():
    assert ev(spot(NOW - 1_000), perp(NOW - 1_000)) is not None


def test_stale_spot_rejected():
    assert ev(spot(NOW - MAX_AGE - 1), perp(NOW)) is None


def test_stale_perp_rejected():
    assert ev(spot(NOW), perp(NOW - MAX_AGE - 1)) is None


def test_boundary_age_equal_to_limit_is_fresh():
    assert ev(spot(NOW - MAX_AGE), perp(NOW - MAX_AGE)) is not None
    assert ev(spot(NOW - MAX_AGE - 1), perp(NOW - MAX_AGE)) is None


def test_missing_timestamp_rejected_when_gate_enabled():
    assert ev(spot(0), perp(NOW)) is None
    assert ev(spot(NOW), perp(0)) is None


def test_future_timestamp_within_skew_tolerance_accepted():
    assert ev(spot(NOW + 3_000), perp(NOW + 3_000)) is not None


def test_future_timestamp_beyond_skew_rejected():
    assert ev(spot(NOW + 60_000), perp(NOW)) is None


@pytest.mark.parametrize("kw", [
    {"max_book_age_ms": None},
    {"max_book_age_ms": 0},
    {"max_book_age_ms": -5},
])
def test_gate_disabled_by_nonpositive_or_missing_limit(kw):
    s, p = spot(0), perp(0)
    assert evaluate("BTCUSDT", s, p, notional_usd=10_000, funding_rate=0.0001,
                    now_ms=NOW, **kw) is not None


def test_gate_inactive_without_now_ms():
    # Direct/unit-test callers that pass no clock keep legacy behaviour.
    assert evaluate("BTCUSDT", spot(0), perp(0), notional_usd=10_000,
                    funding_rate=0.0001, max_book_age_ms=MAX_AGE) is not None


def test_book_is_stale_helper_boundary():
    assert book_is_stale(spot(NOW - MAX_AGE), NOW, MAX_AGE) is False
    assert book_is_stale(spot(NOW - MAX_AGE - 1), NOW, MAX_AGE) is True
    assert book_is_stale(spot(0), NOW, MAX_AGE) is True
    assert book_is_stale(spot(0), NOW, 0) is False


# --- scanner (API) level --------------------------------------------------------

class _Funding:
    rate = 0.0001
    next_settlement_ms = 0


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(main_mod.settings, "admin_token", "")
    monkeypatch.setattr(main_mod.settings, "environment", "development")
    monkeypatch.setattr(main_mod.settings, "max_book_age_ms", MAX_AGE)
    monkeypatch.setattr(main_mod.adapter, "fetch_funding", lambda s: _Funding())
    yield


@pytest.fixture()
def client():
    with TestClient(main_mod.app) as c:
        yield c


def test_scanner_rejects_stale_books_with_explicit_error(client, monkeypatch):
    now = int(time.time() * 1000)
    monkeypatch.setattr(main_mod.adapter, "fetch_book",
                        lambda s, market, limit=20: spot(now - MAX_AGE - 5_000) if market == "spot" else perp(now))
    r = client.get("/api/opportunities?symbols=BTCUSDT")
    assert r.status_code == 200
    rows = r.json()["opportunities"]
    assert rows and "Stale order book" in rows[0].get("error", "")


def test_scanner_accepts_fresh_books(client, monkeypatch):
    now = int(time.time() * 1000)
    monkeypatch.setattr(main_mod.adapter, "fetch_book",
                        lambda s, market, limit=20: spot(now - 1_000) if market == "spot" else perp(now - 1_000))
    r = client.get("/api/opportunities?symbols=BTCUSDT")
    assert r.status_code == 200
    rows = r.json()["opportunities"]
    assert rows and "error" not in rows[0]  # evaluated opportunity, not a stale rejection


# --- adapter receipt stamping ----------------------------------------------------

def test_binance_fetch_book_stamps_receipt_time():
    adapter = BinancePublicAdapter(http_get=lambda url, params: {
        "bids": [["100", "1"]], "asks": [["101", "1"]]})
    before = int(time.time() * 1000)
    book = adapter.fetch_book("BTCUSDT", "spot")
    after = int(time.time() * 1000)
    assert before <= book.ts_ms <= after


def test_bybit_fetch_book_stamps_receipt_time():
    adapter = BybitPublicAdapter(http_get=lambda url, params: {
        "result": {"list": [{"bid1Price": "100", "bid1Size": "1",
                             "ask1Price": "101", "ask1Size": "1"}]}})
    before = int(time.time() * 1000)
    book = adapter.fetch_book("BTCUSDT", "spot")
    after = int(time.time() * 1000)
    assert before <= book.ts_ms <= after
