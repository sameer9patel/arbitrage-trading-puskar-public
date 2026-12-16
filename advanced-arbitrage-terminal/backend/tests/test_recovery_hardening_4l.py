"""Phase 4L — recovery & accounting hardening regressions.

P1: risk counters rebuilt from hydrated positions (closed excluded,
    repeated hydration cannot double-count).
P1: funding settlements record-first (ledger before balance), safe
    DB-failure retry, restart duplicate protection, and crash-window
    reconciliation at hydration.
P2: OMS pair state persisted and restored (recovery works after restart;
    restored pairs cannot re-execute legs).

Isolated temp SQLite databases and stubbed books only — no network,
no production database, PAPER only.
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fastapi.testclient import TestClient

from app import main as main_mod
from app.calculations import BookLevel, OrderBook
from app.oms import PairOrder
from app.paper import PaperAccount, PaperPosition
from app.persistence import AatRepository, PairRow, hydrate_account

ACCOUNT_ID = "paper-main"
MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"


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


def stub_books(monkeypatch, spot=SPOT, perp=PERP):
    monkeypatch.setattr(main_mod.adapter, "fetch_book",
                        lambda symbol, market, limit=20: spot if market == "spot" else perp)


def open_position(pid, qty=1.0, price=100.0, status="OPEN"):
    return PaperPosition(position_id=pid, symbol="BTCUSDT",
                         scenario="A_LONG_SPOT_SHORT_PERP", qty=qty,
                         spot_side="BUY", perp_side="SELL",
                         spot_entry_price=price, perp_entry_price=price,
                         entry_fees_usd=0.0, status=status)


# --- P1: risk counter recovery ----------------------------------------------------

def test_risk_counters_rebuilt_from_open_positions_only():
    main_mod.account.positions = [
        open_position("p1", qty=2.0, price=100.0),
        open_position("p2", qty=1.0, price=50.0),
        open_position("p3", qty=9.0, price=10.0, status="CLOSED"),
        open_position("p4", qty=9.0, price=10.0, status="UNMATCHED"),
    ]
    main_mod._rebuild_risk_counters()
    assert main_mod.risk.open_positions == 2
    assert main_mod.risk.allocated_capital_usd == 250.0
    # Repeated hydration/rebuild must not double-count.
    main_mod._rebuild_risk_counters()
    main_mod._rebuild_risk_counters()
    assert main_mod.risk.open_positions == 2
    assert main_mod.risk.allocated_capital_usd == 250.0


def test_risk_counters_reconcile_after_hydration(tmp_path):
    repo = make_repo(tmp_path)
    repo.upsert_account(PaperAccount(account_id=ACCOUNT_ID, balance_usd=99_000.0))
    repo.save_position(ACCOUNT_ID, open_position("hp1", qty=0.5, price=100_000.0))
    repo.save_position(ACCOUNT_ID, open_position("hp2", qty=0.25, price=100_000.0))
    repo.save_position(ACCOUNT_ID, open_position("hp3", qty=1.0, price=100_000.0, status="CLOSED"))

    fresh = PaperAccount()
    assert hydrate_account(fresh, repo, ACCOUNT_ID) is True
    main_mod.account.positions = fresh.positions
    main_mod._rebuild_risk_counters()
    assert main_mod.risk.open_positions == 2
    assert main_mod.risk.allocated_capital_usd == 75_000.0
    repo.dispose()


# --- P1: funding record-first / retry / restart -------------------------------------

FUNDING_BODY = {"funding_rate": 0.001, "perp_price": 100_000.0, "settlement_id": "stl-1"}


def add_open_position(qty=0.1):
    pos = open_position("fund-pos-1", qty=qty, price=100_000.0)
    pos.perp_entry_price = 100_000.0
    main_mod.account.positions.append(pos)
    return pos


class RecordFailingRepo:
    """Delegates to a real repo but fails the ledger insert (DB down at write)."""
    def __init__(self, real):
        self._real = real

    @property
    def connected(self):
        return self._real.connected

    def record_funding_settlement(self, *args, **kwargs):
        raise RuntimeError("database write failed")

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_funding_ledger_failure_blocks_credit_and_allows_safe_retry(client, monkeypatch, tmp_path):
    repo = make_repo(tmp_path)
    monkeypatch.setattr(main_mod.settings, "environment", "production")
    monkeypatch.setattr(main_mod.settings, "admin_token", "tok-4l")
    headers = {"X-AAT-Token": "tok-4l"}
    pos = add_open_position()
    monkeypatch.setattr(main_mod, "repo", RecordFailingRepo(repo))

    r = client.post("/api/paper/positions/fund-pos-1/funding", json=FUNDING_BODY, headers=headers)
    assert r.status_code == 503
    # Record-first: nothing credited, no in-memory key burned for stl-1.
    assert main_mod.account.balance_usd == 100_000.0
    assert main_mod.account.positions[0].funding_received_usd == 0.0
    assert main_mod.account.funding_key(pos, "stl-1") not in main_mod.account._funding_settlements

    # Retry with a healthy repo: same settlement_id credits exactly once.
    monkeypatch.setattr(main_mod, "repo", repo)
    r2 = client.post("/api/paper/positions/fund-pos-1/funding", json=FUNDING_BODY, headers=headers)
    assert r2.status_code == 200
    assert r2.json()["duplicate"] is False
    assert r2.json()["funding_received_usd"] == pytest.approx(10.0)
    assert main_mod.account.balance_usd == pytest.approx(100_010.0)
    assert len(repo.load_funding_settlements(ACCOUNT_ID)) == 1
    repo.dispose()


def test_funding_duplicate_after_restart_does_not_recredit(client, monkeypatch, tmp_path):
    repo = make_repo(tmp_path)
    monkeypatch.setattr(main_mod, "repo", repo)
    add_open_position()
    r1 = client.post("/api/paper/positions/fund-pos-1/funding", json=FUNDING_BODY)
    assert r1.status_code == 200 and r1.json()["duplicate"] is False
    balance_after_first = main_mod.account.balance_usd
    assert balance_after_first == pytest.approx(100_010.0)

    # Simulate restart: wipe memory, rehydrate from the durable store.
    main_mod.account._funding_settlements.clear()
    assert hydrate_account(main_mod.account, repo, ACCOUNT_ID) is True

    r2 = client.post("/api/paper/positions/fund-pos-1/funding", json=FUNDING_BODY)
    assert r2.status_code == 200
    assert r2.json()["duplicate"] is True
    assert r2.json()["funding_received_usd"] == 0.0
    assert main_mod.account.balance_usd == pytest.approx(balance_after_first)
    assert len(repo.load_funding_settlements(ACCOUNT_ID)) == 1
    repo.dispose()


def test_hydration_reconciles_crash_window_funding_delta(tmp_path):
    """Ledger committed but account/position writes lost (crash window):
    hydration credits the recorded delta exactly once."""
    repo = make_repo(tmp_path)
    repo.upsert_account(PaperAccount(account_id=ACCOUNT_ID, balance_usd=100_000.0))
    repo.save_position(ACCOUNT_ID, open_position("crash-pos", qty=0.25, price=100_000.0))
    recorded = repo.record_funding_settlement(
        ACCOUNT_ID, "crash-pos", "stl-crash", 0.001, 100_000.0, 25.0)
    assert recorded is True

    fresh = PaperAccount()
    assert hydrate_account(fresh, repo, ACCOUNT_ID) is True
    assert fresh.balance_usd == pytest.approx(100_025.0)
    assert fresh.funding_received_usd == pytest.approx(25.0)
    assert fresh.positions[0].funding_received_usd == pytest.approx(25.0)

    # Second hydration (repeated startup) must not credit again.
    again = PaperAccount()
    assert hydrate_account(again, repo, ACCOUNT_ID) is True
    assert again.balance_usd == pytest.approx(100_025.0)
    assert again.funding_received_usd == pytest.approx(25.0)
    repo.dispose()


# --- P2: pair persistence & recovery --------------------------------------------------

def test_pair_restored_after_restart_and_cannot_reexecute(client, monkeypatch, tmp_path):
    stub_books(monkeypatch)
    repo = make_repo(tmp_path)
    monkeypatch.setattr(main_mod, "repo", repo)
    body = {"client_order_id": "pair4l1", "symbol": "BTCUSDT",
            "notional_usd": 5000, "scenario": "A_LONG_SPOT_SHORT_PERP"}
    r1 = client.post("/api/paper/orders/pair", json=body)
    assert r1.status_code == 200 and r1.json()["state"] == "COMPLETE"
    pair_id = r1.json()["pair_id"]
    rows = repo.load_pairs(ACCOUNT_ID)
    assert len(rows) == 1 and rows[0]["pair_id"] == pair_id and rows[0]["state"] == "COMPLETE"

    fills_before = len(main_mod.account.fills)
    balance_before = main_mod.account.balance_usd

    # Simulate restart: drop OMS + memory, hydrate, restore pairs.
    main_mod.oms.pairs.clear()
    main_mod.oms._by_client_id.clear()
    assert hydrate_account(main_mod.account, repo, ACCOUNT_ID) is True
    assert main_mod._restore_pairs() == 1
    restored = main_mod.oms.pairs[pair_id]
    assert restored.state == "COMPLETE"
    assert restored.position is main_mod.account.positions[0]
    assert restored.leg1 is main_mod.account._orders["pair4l1:leg1"]

    # Duplicate submission after restart: same pair, no new fills/charges.
    r2 = client.post("/api/paper/orders/pair", json=body)
    assert r2.status_code == 200 and r2.json()["pair_id"] == pair_id
    assert len(main_mod.account.fills) == fills_before
    assert main_mod.account.balance_usd == pytest.approx(balance_before)
    repo.dispose()


def test_escalated_pair_recovers_after_restart_without_duplicate_legs(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    monkeypatch.setattr(main_mod, "repo", repo)
    acct = PaperAccount(account_id=ACCOUNT_ID, balance_usd=100_000.0)
    cid = "esc4l1"
    thin_spot = book("BTCUSDT", [(99_900, 0.01)], [(100_000, 0.01)])
    deep_perp = book("BTCUSDT", [(100_500, 5)], [(100_600, 5)])
    leg1 = acct.simulate_leg(f"{cid}:leg1", "BTCUSDT", "spot", "BUY", 0.1, thin_spot)
    leg2 = acct.simulate_leg(f"{cid}:leg2", "BTCUSDT", "perp", "SELL", 0.1, deep_perp)
    assert leg1.status == "PARTIAL" and leg2.status == "FILLED"
    position = PaperPosition(position_id="esc-pos-1", symbol="BTCUSDT",
                             scenario="A_LONG_SPOT_SHORT_PERP", qty=leg1.qty_filled,
                             spot_side="BUY", perp_side="SELL",
                             spot_entry_price=leg1.avg_price,
                             perp_entry_price=leg2.avg_price,
                             entry_fees_usd=leg1.fee_usd + leg2.fee_usd, status="OPEN")
    acct.positions.append(position)
    pair = PairOrder(pair_id="pair-esc-1", client_order_id=cid, symbol="BTCUSDT",
                     scenario="A_LONG_SPOT_SHORT_PERP", leg1=leg1, leg2=leg2,
                     state="ESCALATED", position=position,
                     unmatched_qty=leg1.qty_filled - leg2.qty_filled,
                     residual_unhedged_qty=abs(leg1.qty_filled - leg2.qty_filled),
                     hedge_market="perp", hedge_side="BUY", hedge_attempts=0)
    from app.oms import OMS
    oms = OMS(acct)
    oms.pairs[pair.pair_id] = pair
    oms._by_client_id[cid] = pair
    # Persist exactly as the endpoints do.
    repo.upsert_account(acct)
    for f in acct.fills:
        repo.save_fill(ACCOUNT_ID, f)
    repo.save_position(ACCOUNT_ID, position)
    repo.save_pair(ACCOUNT_ID, pair)
    fills_before = len(acct.fills)

    # Simulate restart into the live singletons, then restore.
    main_mod.account.positions.clear()
    assert hydrate_account(main_mod.account, repo, ACCOUNT_ID) is True
    assert main_mod._restore_pairs() == 1
    restored = main_mod.oms.pairs["pair-esc-1"]
    assert restored.state == "ESCALATED"
    assert restored.residual_unhedged_qty == pytest.approx(0.09)
    assert restored.position is main_mod.account.positions[0]

    # Controlled recovery hedges ONLY the residual — legs never re-executed.
    deep_perp_buy = book("BTCUSDT", [(100_500, 5)], [(100_600, 5)])
    recovered = main_mod.oms.recover_unmatched(
        "pair-esc-1", spot_book=SPOT, perp_book=deep_perp_buy)
    assert recovered.state == "COMPLETE"
    assert recovered.hedge_attempts == 1
    assert recovered.hedge_fill.order_id == f"{cid}:hedge:1"
    new_fills = main_mod.account.fills[fills_before:]
    assert [f.order_id for f in new_fills] == [f"{cid}:hedge:1"]
    assert sum(1 for f in main_mod.account.fills if f.order_id == f"{cid}:leg1") == 1
    assert sum(1 for f in main_mod.account.fills if f.order_id == f"{cid}:leg2") == 1
    repo.dispose()


# --- migration parity ---------------------------------------------------------------------

def test_migration_003_defines_pairs_matching_model():
    sql = (MIGRATIONS / "003_paper_pairs.sql").read_text(encoding="utf-8")
    assert re.search(r"CREATE TABLE IF NOT EXISTS aat_paper_pairs\s*\(", sql)
    assert "PRIMARY KEY" in sql and "pair_id" in sql
    for col in {c.name for c in PairRow.__table__.columns}:
        assert re.search(rf"\b{col}\b", sql), f"003 missing column {col}"
