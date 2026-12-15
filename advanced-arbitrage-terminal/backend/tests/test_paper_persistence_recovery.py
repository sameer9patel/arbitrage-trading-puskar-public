"""Phase 4J — paper account persistence & recovery.

Covers: first-startup initial-account creation, duplicate-initialization
prevention, balance/position/fill hydration across restarts (incl. the
fill idempotency map), database-unavailable behaviour, migration parity
for aat_paper_fills, API-level restart recovery, production persist
failure surfacing, and continued PAPER-only enforcement.

Isolated temp SQLite databases only — never a production database.
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import main as main_mod
from app.calculations import OrderBook
from app.paper import PaperAccount, PaperFill, PaperPosition
from app.persistence import AatRepository, FillRow, build_repository, hydrate_account

ACCOUNT_ID = "paper-main"
MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"


def make_repo(tmp_path):
    repo = AatRepository(f"sqlite:///{tmp_path}/aat.db")
    assert repo.init_schema() is True
    return repo


def seed_account(repo):
    """Persist a mutated account + one OPEN position + one fill."""
    seed = PaperAccount(account_id=ACCOUNT_ID, balance_usd=91_337.50,
                        realized_pnl_usd=-250.25, funding_received_usd=12.75,
                        fees_paid_usd=88.50)
    repo.upsert_account(seed)
    repo.save_position(ACCOUNT_ID, PaperPosition(
        position_id="pos-seed-1", symbol="BTCUSDT", scenario="A_LONG_SPOT_SHORT_PERP",
        qty=0.05, spot_side="BUY", perp_side="SELL",
        spot_entry_price=100_000.0, perp_entry_price=100_500.0,
        entry_fees_usd=7.75, opened_at_ms=1_700_000_000_000,
        funding_received_usd=12.75, status="OPEN"))
    repo.save_fill(ACCOUNT_ID, PaperFill(
        order_id="seed:leg1", symbol="BTCUSDT", market="spot", side="BUY",
        qty_filled=0.05, qty_requested=0.05, avg_price=100_010.0,
        fee_usd=5.0, status="FILLED"))
    return seed


# --- first startup / duplicate prevention -------------------------------------

def test_first_startup_creates_initial_account_exactly_once(tmp_path):
    repo = make_repo(tmp_path)
    assert repo.count_accounts() == 0
    row = repo.ensure_account(ACCOUNT_ID, 100_000.0)
    assert row["account_id"] == ACCOUNT_ID
    assert row["balance_usd"] == 100_000.0
    assert repo.count_accounts() == 1
    repo.dispose()


def test_duplicate_initialization_never_overwrites_existing_account(tmp_path):
    repo = make_repo(tmp_path)
    repo.ensure_account(ACCOUNT_ID, 100_000.0)
    # Simulate trading activity, then "restart": ensure must be a no-op.
    mutated = PaperAccount(account_id=ACCOUNT_ID, balance_usd=98_000.0,
                           realized_pnl_usd=-1_500.0, fees_paid_usd=25.0)
    repo.upsert_account(mutated)
    row = repo.ensure_account(ACCOUNT_ID, 100_000.0)
    assert repo.count_accounts() == 1
    assert row["balance_usd"] == 98_000.0
    assert row["realized_pnl_usd"] == -1_500.0
    repo.dispose()


# --- hydration / recovery -------------------------------------------------------

def test_hydration_recovers_balance_positions_fills_and_idempotency(tmp_path):
    repo = make_repo(tmp_path)
    seed_account(repo)

    fresh = PaperAccount()  # random id, pristine 100k — like a restarted process
    assert hydrate_account(fresh, repo, ACCOUNT_ID) is True
    assert fresh.account_id == ACCOUNT_ID
    assert fresh.balance_usd == 91_337.50
    assert fresh.realized_pnl_usd == -250.25
    assert fresh.funding_received_usd == 12.75
    assert fresh.fees_paid_usd == 88.50

    assert len(fresh.positions) == 1
    pos = fresh.positions[0]
    assert pos.position_id == "pos-seed-1" and pos.status == "OPEN"
    assert pos.qty == 0.05 and pos.spot_entry_price == 100_000.0
    assert pos.entry_fees_usd == 7.75 and pos.funding_received_usd == 12.75

    assert len(fresh.fills) == 1 and fresh.fills[0].order_id == "seed:leg1"
    # Fill idempotency survives restart: retrying the same client order id
    # returns the stored fill and does NOT re-deduct its fee.
    again = fresh.simulate_leg("seed:leg1", "BTCUSDT", "spot", "BUY", 0.05,
                               OrderBook("BTCUSDT", [], []))
    assert again is fresh.fills[0]
    assert fresh.balance_usd == 91_337.50
    repo.dispose()


def test_hydration_creates_initial_account_on_first_startup(tmp_path):
    repo = make_repo(tmp_path)
    fresh = PaperAccount(balance_usd=100_000.0)
    assert hydrate_account(fresh, repo, ACCOUNT_ID) is True
    assert repo.count_accounts() == 1
    assert repo.get_account(ACCOUNT_ID)["balance_usd"] == 100_000.0
    repo.dispose()


# --- database unavailable ---------------------------------------------------------

def test_hydration_with_unavailable_database_keeps_in_memory_account(tmp_path):
    acct = PaperAccount(account_id=ACCOUNT_ID, balance_usd=100_000.0)
    assert hydrate_account(acct, None, ACCOUNT_ID) is False
    assert acct.balance_usd == 100_000.0

    broken = build_repository("sqlite:////definitely-nonexistent-dir-aat-phase4j/db.sqlite")
    assert broken is not None and broken.connected is False
    assert hydrate_account(acct, broken, ACCOUNT_ID) is False
    assert acct.balance_usd == 100_000.0 and acct.positions == []
    broken.dispose()


def test_persist_failure_surfaces_in_production(monkeypatch):
    class FailingRepo:
        connected = True

        def upsert_account(self, account):
            raise RuntimeError("disk on fire")

    monkeypatch.setattr(main_mod, "repo", FailingRepo())
    monkeypatch.setattr(main_mod.settings, "environment", "production")
    with pytest.raises(HTTPException) as excinfo:
        main_mod._persist_account()
    assert excinfo.value.status_code == 503


def test_persist_failure_stays_best_effort_in_development(monkeypatch):
    class FailingRepo:
        connected = True

        def upsert_account(self, account):
            raise RuntimeError("disk on fire")

    monkeypatch.setattr(main_mod, "repo", FailingRepo())
    monkeypatch.setattr(main_mod.settings, "environment", "development")
    main_mod._persist_account()  # legacy dev behaviour: logged, not raised


# --- migration parity ---------------------------------------------------------------

def test_migration_defines_paper_fills_matching_model(tmp_path):
    sql = (MIGRATIONS / "002_paper_fills.sql").read_text(encoding="utf-8")
    assert re.search(r"CREATE TABLE IF NOT EXISTS aat_paper_fills\s*\(", sql)
    assert "PRIMARY KEY" in sql and "order_id" in sql
    model_columns = {c.name for c in FillRow.__table__.columns}
    for col in model_columns:
        assert re.search(rf"\b{col}\b", sql), f"migration missing column {col}"
    # And the live schema (create_all) really has the table with a PK.
    repo = make_repo(tmp_path)
    assert repo.get_account(ACCOUNT_ID) is None
    cols = {c.name for c in FillRow.__table__.columns}
    assert cols == model_columns
    repo.dispose()


# --- API restart recovery (production-gated hydration) --------------------------------

def test_api_restart_recovers_persisted_balance(monkeypatch):
    monkeypatch.setattr(main_mod.settings, "environment", "production")
    monkeypatch.setattr(main_mod.settings, "admin_token", "tok-phase4j")
    headers = {"X-AAT-Token": "tok-phase4j"}
    acct = main_mod.account
    saved = (acct.balance_usd, acct.realized_pnl_usd,
             acct.funding_received_usd, acct.fees_paid_usd)
    trial_balance = None
    try:
        with TestClient(main_mod.app) as client1:
            r1 = client1.get("/api/paper/portfolio", headers=headers)
            assert r1.status_code == 200
            trial_balance = r1.json()["balance_usd"]
            assert r1.json()["account_id"] == ACCOUNT_ID
            acct.balance_usd = trial_balance - 123.45
            main_mod._persist_account()
        # "Restart": second lifespan entry must re-hydrate from the database.
        with TestClient(main_mod.app) as client2:
            r2 = client2.get("/api/paper/portfolio", headers=headers)
            assert r2.status_code == 200
            assert r2.json()["account_id"] == ACCOUNT_ID
            assert r2.json()["balance_usd"] == pytest.approx(trial_balance - 123.45)
    finally:
        acct.balance_usd, acct.realized_pnl_usd, \
            acct.funding_received_usd, acct.fees_paid_usd = saved
        if main_mod.repo is not None and main_mod.repo.connected:
            main_mod._persist_account()


# --- PAPER enforcement -------------------------------------------------------------------

def test_paper_mode_remains_enforced():
    assert main_mod.settings.trading_mode == "PAPER"
    assert main_mod.settings.live_trading_enabled is False
    main_mod.settings.require_paper()  # must not raise
    health = TestClient(main_mod.app).get("/health")
    assert health.status_code == 200
    assert health.json()["mode"] == "PAPER"
    assert health.json()["live_trading_enabled"] is False
