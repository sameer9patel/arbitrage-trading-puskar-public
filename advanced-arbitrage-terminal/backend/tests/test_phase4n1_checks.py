"""Phase 4N.1 targeted checks.

1. Concurrent duplicate pair submissions: many threads submit the same
   client_order_id simultaneously (endpoint level and OMS level). Exactly
   one pair/position may be created; legs execute once; risk counters
   increment exactly once.

2. Legacy funding (pre-ledger) followed by new settlements across
   repeated hydration: legacy funding is never debited, new settlements
   credit exactly once, duplicates after restart do not re-credit.

Local stubbed books + temp SQLite only. PAPER only.
"""
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fastapi.testclient import TestClient

from app import main as main_mod
from app.calculations import BookLevel, OrderBook
from app.paper import PaperAccount, PaperPosition
from app.persistence import AatRepository, hydrate_account

ACCOUNT_ID = "paper-main"


def book(symbol, bids, asks):
    return OrderBook(symbol, [BookLevel(p, q) for p, q in bids],
                     [BookLevel(p, q) for p, q in asks])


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
    main_mod.risk.open_positions = 0
    main_mod.risk.allocated_capital_usd = 0.0
    main_mod.risk.unhedged_exposure_usd = 0.0
    main_mod.risk.kill_switch = False
    monkeypatch.setattr(main_mod.settings, "admin_token", "")
    monkeypatch.setattr(main_mod.settings, "environment", "development")
    yield


@pytest.fixture()
def client():
    with TestClient(main_mod.app) as c:
        yield c


def make_repo(tmp_path):
    repo = AatRepository(f"sqlite:///{tmp_path}/aat.db")
    assert repo.init_schema() is True
    return repo


def stub_books(monkeypatch):
    monkeypatch.setattr(main_mod.adapter, "fetch_book",
                        lambda symbol, market, limit=20: SPOT if market == "spot" else PERP)


# --- Check 1: concurrent duplicates -------------------------------------------------

def test_concurrent_duplicate_pair_submissions_endpoint_level(monkeypatch):
    stub_books(monkeypatch)
    barrier = threading.Barrier(8)

    def submit(_):
        barrier.wait(timeout=10)
        req = main_mod.PairRequest(client_order_id="conc4n1", symbol="BTCUSDT",
                                   notional_usd=5000, scenario="A_LONG_SPOT_SHORT_PERP")
        return main_mod.paper_pair(req, None)

    old_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)  # force frequent thread switches to expose races
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(submit, range(8)))
    finally:
        sys.setswitchinterval(old_interval)

    assert len({r["pair_id"] for r in results}) == 1
    assert all(r["state"] == "COMPLETE" for r in results)
    # Exactly one position, one execution of each leg, fees charged once.
    assert len([p for p in main_mod.account.positions if p.status == "OPEN"]) == 1
    assert sum(1 for f in main_mod.account.fills if f.order_id == "conc4n1:leg1") == 1
    assert sum(1 for f in main_mod.account.fills if f.order_id == "conc4n1:leg2") == 1
    total_fees = sum(f.fee_usd for f in main_mod.account.fills)
    assert main_mod.account.fees_paid_usd == pytest.approx(total_fees)
    assert main_mod.account.balance_usd == pytest.approx(100_000.0 - total_fees)
    # Risk counters: exactly one increment despite 8 concurrent submissions.
    assert main_mod.risk.open_positions == 1
    pos = main_mod.account.positions[0]
    assert main_mod.risk.allocated_capital_usd == pytest.approx(pos.qty * pos.spot_entry_price)


def test_concurrent_duplicate_pair_submissions_oms_level():
    barrier = threading.Barrier(8)

    def submit(_):
        barrier.wait(timeout=10)
        return main_mod.oms.execute_pair(
            client_order_id="conc4n1-oms", symbol="BTCUSDT",
            scenario="A_LONG_SPOT_SHORT_PERP", qty=0.05,
            spot_book=SPOT, perp_book=PERP, now_ms=1_700_000_000_000)

    old_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)  # force frequent thread switches to expose races
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(submit, range(8)))
    finally:
        sys.setswitchinterval(old_interval)

    assert len({p.pair_id for p in results}) == 1
    assert len(main_mod.oms.pairs) == 1
    assert len([p for p in main_mod.account.positions if p.status == "OPEN"]) == 1
    assert sum(1 for f in main_mod.account.fills if f.order_id == "conc4n1-oms:leg1") == 1
    assert sum(1 for f in main_mod.account.fills if f.order_id == "conc4n1-oms:leg2") == 1


# --- Check 2: legacy funding then new settlements, repeated hydration ----------------

def test_legacy_funding_then_new_settlements_across_repeated_hydration(client, monkeypatch, tmp_path):
    repo = make_repo(tmp_path)
    # Legacy state: funding applied+persisted BEFORE the ledger existed.
    repo.upsert_account(PaperAccount(account_id=ACCOUNT_ID, balance_usd=99_987.25,
                                     funding_received_usd=12.75))
    repo.save_position(ACCOUNT_ID, PaperPosition(
        position_id="legacy-pos", symbol="BTCUSDT", scenario="A_LONG_SPOT_SHORT_PERP",
        qty=0.25, spot_side="BUY", perp_side="SELL",
        spot_entry_price=100_000.0, perp_entry_price=100_000.0, entry_fees_usd=0.0,
        funding_received_usd=12.75, status="OPEN"))
    monkeypatch.setattr(main_mod, "repo", repo)

    # Hydrate legacy state: no ledger rows -> nothing debited or credited.
    assert hydrate_account(main_mod.account, repo, ACCOUNT_ID) is True
    assert main_mod.account.balance_usd == pytest.approx(99_987.25)
    assert main_mod.account.funding_received_usd == pytest.approx(12.75)
    assert main_mod.account.positions[0].funding_received_usd == pytest.approx(12.75)

    # New settlement #1 (ledger-backed): +25.00 exactly once.
    r1 = client.post("/api/paper/positions/legacy-pos/funding", json={
        "funding_rate": 0.001, "perp_price": 100_000.0, "settlement_id": "stl-new-1"})
    assert r1.status_code == 200 and r1.json()["duplicate"] is False
    assert main_mod.account.balance_usd == pytest.approx(100_012.25)
    assert main_mod.account.funding_received_usd == pytest.approx(37.75)
    assert main_mod.account.positions[0].funding_received_usd == pytest.approx(37.75)

    # Repeated hydration (restart): ledger_total (25) < account funding
    # (37.75 incl. legacy) -> no debit, no double credit.
    for _ in range(2):
        main_mod.account._funding_settlements.clear()
        assert hydrate_account(main_mod.account, repo, ACCOUNT_ID) is True
        assert main_mod.account.balance_usd == pytest.approx(100_012.25)
        assert main_mod.account.funding_received_usd == pytest.approx(37.75)
        assert main_mod.account.positions[0].funding_received_usd == pytest.approx(37.75)

    # Duplicate resubmission of the new settlement after restart: no re-credit.
    r2 = client.post("/api/paper/positions/legacy-pos/funding", json={
        "funding_rate": 0.001, "perp_price": 100_000.0, "settlement_id": "stl-new-1"})
    assert r2.status_code == 200 and r2.json()["duplicate"] is True
    assert main_mod.account.balance_usd == pytest.approx(100_012.25)

    # Settlement #2 (different id): credits once more; hydration still inert.
    r3 = client.post("/api/paper/positions/legacy-pos/funding", json={
        "funding_rate": 0.001, "perp_price": 100_000.0, "settlement_id": "stl-new-2"})
    assert r3.status_code == 200 and r3.json()["duplicate"] is False
    assert main_mod.account.balance_usd == pytest.approx(100_037.25)
    assert main_mod.account.funding_received_usd == pytest.approx(62.75)

    assert hydrate_account(main_mod.account, repo, ACCOUNT_ID) is True
    assert main_mod.account.balance_usd == pytest.approx(100_037.25)
    assert main_mod.account.funding_received_usd == pytest.approx(62.75)
    assert main_mod.account.positions[0].funding_received_usd == pytest.approx(62.75)
    assert len(repo.load_funding_settlements(ACCOUNT_ID)) == 2
    repo.dispose()
