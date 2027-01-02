"""Phase 4Q (P1): production persistence must fail closed.

If the production repository is None (build_repository returned None) or
disconnected, every paper-state mutating endpoint (pair, close, funding,
recover) returns HTTP 503 BEFORE any in-memory mutation. A healthy
repository works normally; local development keeps legacy in-memory
behaviour. Health endpoints must identify persistence unavailability.

Local stubbed books + temp SQLite only. PAPER only.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fastapi.testclient import TestClient

from app import main as main_mod
from app.calculations import BookLevel, OrderBook
from app.oms import PairOrder
from app.paper import PaperPosition
from app.persistence import AatRepository, build_repository

ACCOUNT_ID = "paper-main"
TOKEN = "tok-4q"
HEADERS = {"X-AAT-Token": TOKEN}


def book(symbol, bids, asks):
    return OrderBook(symbol, [BookLevel(p, q) for p, q in bids],
                     [BookLevel(p, q) for p, q in asks])


SPOT = book("BTCUSDT", [(99_900, 5)], [(100_000, 5)])
PERP = book("BTCUSDT", [(100_500, 5)], [(100_600, 5)])
PAIR_BODY = {"client_order_id": "p1-4q", "symbol": "BTCUSDT",
             "notional_usd": 5000, "scenario": "A_LONG_SPOT_SHORT_PERP"}


def _reset_all():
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
    main_mod.risk.realized_pnl_today_usd = 0.0


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    _reset_all()
    monkeypatch.setattr(main_mod.settings, "admin_token", "")
    monkeypatch.setattr(main_mod.settings, "environment", "development")
    yield
    _reset_all()  # teardown: leave no state for other files' fixtures


@pytest.fixture()
def client():
    with TestClient(main_mod.app) as c:
        yield c


def stub_books(monkeypatch):
    monkeypatch.setattr(main_mod.adapter, "fetch_book",
                        lambda symbol, market, limit=20: SPOT if market == "spot" else PERP)


def production(monkeypatch):
    monkeypatch.setattr(main_mod.settings, "environment", "production")
    monkeypatch.setattr(main_mod.settings, "admin_token", TOKEN)


def seed_open_position(position_id="pos-4q"):
    pos = PaperPosition(position_id=position_id, symbol="BTCUSDT",
                        scenario="A_LONG_SPOT_SHORT_PERP", qty=0.25,
                        spot_side="BUY", perp_side="SELL",
                        spot_entry_price=100_000.0, perp_entry_price=100_500.0,
                        entry_fees_usd=0.0, status="OPEN")
    main_mod.account.positions.append(pos)
    return pos


def disconnected_repo():
    repo = AatRepository("sqlite:////definitely-nonexistent-dir-aat-phase4q/db.sqlite")
    assert repo.init_schema() is False
    assert repo.connected is False
    return repo


# --- build_repository contract --------------------------------------------------

def test_build_repository_none_for_empty_url_and_disconnected_for_bad_url():
    assert build_repository("") is None
    repo = disconnected_repo()
    assert repo is not None and repo.connected is False
    repo.dispose()


# --- production: repository None --------------------------------------------------

def test_production_repo_none_pair_refused_without_mutation(client, monkeypatch):
    stub_books(monkeypatch)
    production(monkeypatch)
    monkeypatch.setattr(main_mod, "repo", None)

    r = client.post("/api/paper/orders/pair", json=PAIR_BODY, headers=HEADERS)

    assert r.status_code == 503
    assert main_mod.account.positions == []
    assert main_mod.account.fills == []
    assert main_mod.account.balance_usd == pytest.approx(100_000.0)
    assert main_mod.risk.open_positions == 0


# --- production: repository disconnected -------------------------------------------

def test_production_disconnected_repo_refuses_all_paper_mutations(client, monkeypatch):
    stub_books(monkeypatch)
    production(monkeypatch)
    repo = disconnected_repo()
    monkeypatch.setattr(main_mod, "repo", repo)
    pos = seed_open_position()
    pair = PairOrder(pair_id="pair-4q", client_order_id="rec-4q", symbol="BTCUSDT",
                     scenario="A_LONG_SPOT_SHORT_PERP", state="ESCALATED",
                     residual_unhedged_qty=0.02, hedge_market="spot", hedge_side="SELL")
    main_mod.oms.pairs[pair.pair_id] = pair
    main_mod.oms._by_client_id[pair.client_order_id] = pair

    r_pair = client.post("/api/paper/orders/pair", json=PAIR_BODY, headers=HEADERS)
    r_close = client.post(f"/api/paper/positions/{pos.position_id}/close", headers=HEADERS)
    r_funding = client.post(f"/api/paper/positions/{pos.position_id}/funding", headers=HEADERS, json={
        "funding_rate": 0.001, "perp_price": 100_000.0, "settlement_id": "stl-4q"})
    r_recover = client.post(f"/api/paper/pairs/{pair.pair_id}/recover", headers=HEADERS)

    for name, r in (("pair", r_pair), ("close", r_close),
                    ("funding", r_funding), ("recover", r_recover)):
        assert r.status_code == 503, f"{name}: expected 503, got {r.status_code}"
    # Nothing mutated: no fills, position still OPEN, no funding credited.
    assert main_mod.account.fills == []
    assert pos.status == "OPEN"
    assert pos.funding_received_usd == 0.0
    assert main_mod.account.balance_usd == pytest.approx(100_000.0)
    assert pair.state == "ESCALATED"
    repo.dispose()


# --- production: healthy repository -------------------------------------------------

def test_production_healthy_repo_pair_succeeds_and_persists(client, monkeypatch, tmp_path):
    stub_books(monkeypatch)
    production(monkeypatch)
    repo = AatRepository(f"sqlite:///{tmp_path}/aat.db")
    assert repo.init_schema() is True
    monkeypatch.setattr(main_mod, "repo", repo)

    r = client.post("/api/paper/orders/pair", json=PAIR_BODY, headers=HEADERS)

    assert r.status_code == 200 and r.json()["state"] == "COMPLETE"
    assert len(repo.load_positions(ACCOUNT_ID)) == 1
    assert repo.get_account(ACCOUNT_ID)["balance_usd"] == pytest.approx(main_mod.account.balance_usd)
    repo.dispose()


# --- development: legacy behaviour preserved -------------------------------------------

def test_development_repo_none_keeps_in_memory_behaviour(client, monkeypatch):
    stub_books(monkeypatch)
    monkeypatch.setattr(main_mod, "repo", None)  # env stays development (fixture)

    r = client.post("/api/paper/orders/pair", json=PAIR_BODY)

    assert r.status_code == 200 and r.json()["state"] == "COMPLETE"
    assert len(main_mod.account.positions) == 1


# --- health reporting -----------------------------------------------------------------

def test_health_identifies_persistence_unavailability(client, monkeypatch, tmp_path):
    production(monkeypatch)
    monkeypatch.setattr(main_mod, "repo", None)

    h = client.get("/health")
    assert h.status_code == 200  # liveness endpoint stays up
    assert h.json()["persistence_connected"] is False
    assert h.json()["persistence_required"] is True
    assert h.json()["live_trading_enabled"] is False

    sh = client.get("/api/system/health")
    assert sh.status_code == 200
    assert sh.json()["persistence_connected"] is False
    assert sh.json()["persistence_required"] is True

    # Healthy production repository is reported truthfully too.
    repo = AatRepository(f"sqlite:///{tmp_path}/aat.db")
    assert repo.init_schema() is True
    monkeypatch.setattr(main_mod, "repo", repo)
    assert client.get("/health").json()["persistence_connected"] is True
    assert client.get("/api/system/health").json()["persistence_connected"] is True
    repo.dispose()
