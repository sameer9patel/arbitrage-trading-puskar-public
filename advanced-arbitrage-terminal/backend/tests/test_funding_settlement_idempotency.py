"""Regression tests: mandatory exchange settlement_id for funding accrual.

Defect: the funding endpoint fell back to a server-derived key
`auto:{funding_rate}:{perp_price}` when settlement_id was missing. Two
genuine settlements can share identical rate and price, so the second
was wrongly rejected as a duplicate.

Contract under test:
- settlement_id (exchange settlement timestamp / unique id) is mandatory;
  missing/empty -> HTTP 422, nothing credited.
- Dedup key is (position_id, settlement_id) only — never rate/price.
- Duplicates return duplicate=true and credit zero (balance, cumulative
  funding and close-time daily PnL unchanged).
- Same rate+price with different settlement ids are both credited.
- Same settlement id on different positions is independent.
- Processed ids are persisted (aat_funding_settlements) so duplicate
  protection survives restarts, not just the in-memory set.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fastapi.testclient import TestClient

from app import main as main_mod
from app.calculations import BookLevel, OrderBook
from app.persistence import AatRepository


def book(symbol, bids, asks):
    return OrderBook(symbol, [BookLevel(p, q) for p, q in bids], [BookLevel(p, q) for p, q in asks])


SPOT = book("BTCUSDT", [(99_900, 5)], [(100_000, 5)])
PERP = book("BTCUSDT", [(100_500, 5)], [(100_600, 5)])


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


def _open_position(client, client_order_id):
    r = client.post("/api/paper/orders/pair", json={
        "client_order_id": client_order_id, "symbol": "BTCUSDT", "notional_usd": 5000,
        "scenario": "A_LONG_SPOT_SHORT_PERP"})
    assert r.status_code == 200, r.text
    return r.json()["position"]["position_id"]


def _fund(client, pos_id, **kw):
    payload = {"funding_rate": 0.001, "perp_price": 100_500}
    payload.update(kw)
    return client.post(f"/api/paper/positions/{pos_id}/funding", json=payload)


# --- 1. settlement_id is mandatory -------------------------------------------

def test_missing_or_empty_settlement_id_rejected_422(client):
    pos_id = _open_position(client, "fs-missing")
    bal, cum = main_mod.account.balance_usd, main_mod.account.funding_received_usd
    for payload in (
        {},                                          # missing entirely
        {"settlement_id": ""},                       # empty
        {"settlement_id": "   "},                    # whitespace-only
        {"settlement_id": None},                     # null
    ):
        r = _fund(client, pos_id, **payload)
        assert r.status_code == 422, (payload, r.status_code, r.text)
    assert main_mod.account.balance_usd == bal
    assert main_mod.account.funding_received_usd == cum == 0.0


# --- 2. Same ID twice -> second credits zero ----------------------------------

def test_same_settlement_id_twice_second_credits_zero(client):
    pos_id = _open_position(client, "fs-dup")
    first = _fund(client, pos_id, settlement_id="binance:BTCUSDT:1700000000000")
    assert first.status_code == 200 and first.json()["duplicate"] is False
    assert first.json()["funding_received_usd"] > 0
    bal, cum = main_mod.account.balance_usd, main_mod.account.funding_received_usd
    dup = _fund(client, pos_id, settlement_id="binance:BTCUSDT:1700000000000")
    assert dup.status_code == 200
    assert dup.json()["duplicate"] is True
    assert dup.json()["funding_received_usd"] == 0.0
    assert main_mod.account.balance_usd == bal
    assert main_mod.account.funding_received_usd == cum


# --- 3. Same rate+price, different IDs -> both credited ------------------------

def test_same_rate_and_price_different_ids_both_credited(client):
    pos_id = _open_position(client, "fs-genuine")
    a = _fund(client, pos_id, settlement_id="1700000000000")
    b = _fund(client, pos_id, settlement_id="1700028800000")  # next 8h settlement, same rate/price
    assert a.json()["duplicate"] is False and b.json()["duplicate"] is False
    assert a.json()["funding_received_usd"] > 0
    assert b.json()["funding_received_usd"] == pytest.approx(a.json()["funding_received_usd"])
    assert main_mod.account.funding_received_usd == pytest.approx(
        a.json()["funding_received_usd"] + b.json()["funding_received_usd"])


# --- 4. Same settlement ID, different positions -> independent -----------------

def test_same_settlement_id_on_different_positions_independent(client):
    pos1 = _open_position(client, "fs-pos1")
    pos2 = _open_position(client, "fs-pos2")
    assert pos1 != pos2
    a = _fund(client, pos1, settlement_id="1700000000000")
    b = _fund(client, pos2, settlement_id="1700000000000")
    assert a.json()["duplicate"] is False and b.json()["duplicate"] is False
    assert a.json()["funding_received_usd"] > 0 and b.json()["funding_received_usd"] > 0
    # ...while a resubmit on pos1 is still a duplicate for pos1 only.
    dup = _fund(client, pos1, settlement_id="1700000000000")
    assert dup.json()["duplicate"] is True and dup.json()["funding_received_usd"] == 0.0


# --- 5. Duplicate protection survives persistence/restart -----------------------

def test_duplicate_protection_survives_restart_via_repository(client):
    pos_id = _open_position(client, "fs-restart")
    first = _fund(client, pos_id, settlement_id="1700000000000")
    assert first.json()["duplicate"] is False
    bal, cum = main_mod.account.balance_usd, main_mod.account.funding_received_usd
    # Simulate restart of the in-memory dedup state only: from here the
    # durable ledger must be what rejects the duplicate.
    main_mod.account._funding_settlements.clear()
    dup = _fund(client, pos_id, settlement_id="1700000000000")
    assert dup.json()["duplicate"] is True
    assert dup.json()["funding_received_usd"] == 0.0
    assert main_mod.account.balance_usd == bal
    assert main_mod.account.funding_received_usd == cum


def test_repository_funding_ledger_survives_new_instance(tmp_path):
    url = f"sqlite:///{tmp_path / 'aat_funding.db'}"
    repo1 = AatRepository(url)
    assert repo1.init_schema() is True
    assert repo1.record_funding_settlement("paper-x", "pos-1", "1700000000000", 0.001, 100_500, 10.05) is True
    # Same pair again -> already recorded.
    assert repo1.record_funding_settlement("paper-x", "pos-1", "1700000000000", 0.001, 100_500, 10.05) is False
    # Same settlement id, different position -> independent row.
    assert repo1.record_funding_settlement("paper-x", "pos-2", "1700000000000", 0.001, 100_500, 10.05) is True
    repo1.dispose()
    # "Restart": a brand-new repository/engine on the same database file.
    repo2 = AatRepository(url)
    assert repo2.init_schema() is True
    assert repo2.funding_settlement_exists("pos-1", "1700000000000") is True
    assert repo2.funding_settlement_exists("pos-1", "1700028800000") is False
    assert repo2.funding_settlement_exists("pos-2", "1700000000000") is True
    assert repo2.load_funding_settlement_keys("paper-x") == {
        "pos-1:1700000000000", "pos-2:1700000000000"}
    repo2.dispose()
