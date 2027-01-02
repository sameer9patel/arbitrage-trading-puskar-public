"""Phase 4N — P1-A/P1-B regression tests (from the Phase 4M audit).

P1-A: account-level funding reconciliation during hydration. Crash
windows: (1) ledger committed, position write lost; (2) position write
committed, account write lost; (3) account write committed. Funding
must be credited exactly once in every window, never debited for
legacy (pre-ledger) funding, and duplicates after recovery must not
re-credit.

P1-B: risk counters increment only for genuinely new pairs — never for
same-process or post-restart idempotent replays.

Isolated temp SQLite + stubbed books only. PAPER only.
"""
import sys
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


# --- P1-A crash-window seeding ----------------------------------------------------

def seed_crash_state(repo, *, acct_balance, acct_funding, pos_funding, ledger_amounts):
    repo.upsert_account(PaperAccount(account_id=ACCOUNT_ID, balance_usd=acct_balance,
                                     funding_received_usd=acct_funding))
    repo.save_position(ACCOUNT_ID, PaperPosition(
        position_id="crash-pos", symbol="BTCUSDT", scenario="A_LONG_SPOT_SHORT_PERP",
        qty=0.25, spot_side="BUY", perp_side="SELL",
        spot_entry_price=100_000.0, perp_entry_price=100_000.0, entry_fees_usd=0.0,
        funding_received_usd=pos_funding, status="OPEN"))
    for i, amt in enumerate(ledger_amounts):
        assert repo.record_funding_settlement(
            ACCOUNT_ID, "crash-pos", f"stl-{i}", 0.001, 100_000.0, amt) is True


def hydrate_fresh(repo):
    fresh = PaperAccount()
    assert hydrate_account(fresh, repo, ACCOUNT_ID) is True
    return fresh


def test_crash_after_ledger_before_position_persist_credits_once(tmp_path):
    repo = make_repo(tmp_path)
    seed_crash_state(repo, acct_balance=100_000.0, acct_funding=0.0,
                     pos_funding=0.0, ledger_amounts=[25.0])
    acct = hydrate_fresh(repo)
    assert acct.balance_usd == pytest.approx(100_025.0)
    assert acct.funding_received_usd == pytest.approx(25.0)
    assert acct.positions[0].funding_received_usd == pytest.approx(25.0)
    repo.dispose()


def test_crash_after_position_before_account_persist_credits_once(tmp_path):
    """The 4M P1-A window: position row already carries the funding, the
    account row does not. Account-level delta must credit exactly once
    (not zero — the 4L per-position-only bug — and not twice)."""
    repo = make_repo(tmp_path)
    seed_crash_state(repo, acct_balance=100_000.0, acct_funding=0.0,
                     pos_funding=25.0, ledger_amounts=[25.0])
    acct = hydrate_fresh(repo)
    assert acct.balance_usd == pytest.approx(100_025.0)
    assert acct.funding_received_usd == pytest.approx(25.0)
    assert acct.positions[0].funding_received_usd == pytest.approx(25.0)
    repo.dispose()


def test_crash_after_account_persist_is_unchanged(tmp_path):
    repo = make_repo(tmp_path)
    seed_crash_state(repo, acct_balance=100_025.0, acct_funding=25.0,
                     pos_funding=25.0, ledger_amounts=[25.0])
    acct = hydrate_fresh(repo)
    assert acct.balance_usd == pytest.approx(100_025.0)
    assert acct.funding_received_usd == pytest.approx(25.0)
    assert acct.positions[0].funding_received_usd == pytest.approx(25.0)
    repo.dispose()


def test_repeated_hydration_never_double_credits(tmp_path):
    repo = make_repo(tmp_path)
    seed_crash_state(repo, acct_balance=100_000.0, acct_funding=0.0,
                     pos_funding=25.0, ledger_amounts=[25.0])
    for _ in range(3):
        acct = hydrate_fresh(repo)
        assert acct.balance_usd == pytest.approx(100_025.0)
        assert acct.funding_received_usd == pytest.approx(25.0)
    repo.dispose()


def test_legacy_funding_without_ledger_is_never_debited(tmp_path):
    repo = make_repo(tmp_path)
    seed_crash_state(repo, acct_balance=99_987.25, acct_funding=12.75,
                     pos_funding=12.75, ledger_amounts=[])
    acct = hydrate_fresh(repo)
    assert acct.balance_usd == pytest.approx(99_987.25)
    assert acct.funding_received_usd == pytest.approx(12.75)
    assert acct.positions[0].funding_received_usd == pytest.approx(12.75)
    repo.dispose()


def test_duplicate_settlement_after_recovery_does_not_recredit(client, monkeypatch, tmp_path):
    repo = make_repo(tmp_path)
    seed_crash_state(repo, acct_balance=100_000.0, acct_funding=0.0,
                     pos_funding=25.0, ledger_amounts=[25.0])
    monkeypatch.setattr(main_mod, "repo", repo)
    # Restart + recovery hydration into the live account.
    assert hydrate_account(main_mod.account, repo, ACCOUNT_ID) is True
    assert main_mod.account.balance_usd == pytest.approx(100_025.0)

    r = client.post("/api/paper/positions/crash-pos/funding", json={
        "funding_rate": 0.001, "perp_price": 100_000.0, "settlement_id": "stl-0"})
    assert r.status_code == 200
    assert r.json()["duplicate"] is True
    assert r.json()["funding_received_usd"] == 0.0
    assert main_mod.account.balance_usd == pytest.approx(100_025.0)
    assert len(repo.load_funding_settlements(ACCOUNT_ID)) == 1
    repo.dispose()


# --- P1-B risk counters on duplicate pair submission -----------------------------

PAIR_BODY = {"symbol": "BTCUSDT", "notional_usd": 5000, "scenario": "A_LONG_SPOT_SHORT_PERP"}


def test_same_process_duplicate_pair_does_not_inflate_risk_counters(client, monkeypatch):
    stub_books(monkeypatch)
    r1 = client.post("/api/paper/orders/pair", json={**PAIR_BODY, "client_order_id": "dup4n1"})
    assert r1.status_code == 200 and r1.json()["state"] == "COMPLETE"
    assert main_mod.risk.open_positions == 1
    allocated_once = main_mod.risk.allocated_capital_usd
    assert allocated_once > 0

    r2 = client.post("/api/paper/orders/pair", json={**PAIR_BODY, "client_order_id": "dup4n1"})
    assert r2.status_code == 200 and r2.json()["pair_id"] == r1.json()["pair_id"]
    assert main_mod.risk.open_positions == 1
    assert main_mod.risk.allocated_capital_usd == allocated_once


def test_genuinely_new_pairs_increment_each_time(client, monkeypatch):
    stub_books(monkeypatch)
    client.post("/api/paper/orders/pair", json={**PAIR_BODY, "client_order_id": "new4n1"})
    assert main_mod.risk.open_positions == 1
    client.post("/api/paper/orders/pair", json={**PAIR_BODY, "client_order_id": "new4n2"})
    assert main_mod.risk.open_positions == 2
    # And their duplicates still do not increment.
    client.post("/api/paper/orders/pair", json={**PAIR_BODY, "client_order_id": "new4n1"})
    assert main_mod.risk.open_positions == 2


def test_post_restart_duplicate_pair_does_not_inflate_risk_counters(client, monkeypatch, tmp_path):
    stub_books(monkeypatch)
    repo = make_repo(tmp_path)
    monkeypatch.setattr(main_mod, "repo", repo)
    r1 = client.post("/api/paper/orders/pair", json={**PAIR_BODY, "client_order_id": "rst4n1"})
    assert r1.status_code == 200 and main_mod.risk.open_positions == 1
    pair_id = r1.json()["pair_id"]

    # Restart: wipe OMS/risk memory, hydrate + restore + rebuild counters.
    main_mod.oms.pairs.clear()
    main_mod.oms._by_client_id.clear()
    main_mod.risk.open_positions = 0
    main_mod.risk.allocated_capital_usd = 0.0
    assert hydrate_account(main_mod.account, repo, ACCOUNT_ID) is True
    assert main_mod._restore_pairs() == 1
    main_mod._rebuild_risk_counters()
    assert main_mod.risk.open_positions == 1
    allocated_after_restart = main_mod.risk.allocated_capital_usd

    r2 = client.post("/api/paper/orders/pair", json={**PAIR_BODY, "client_order_id": "rst4n1"})
    assert r2.status_code == 200 and r2.json()["pair_id"] == pair_id
    assert main_mod.risk.open_positions == 1
    assert main_mod.risk.allocated_capital_usd == allocated_after_restart
    repo.dispose()
