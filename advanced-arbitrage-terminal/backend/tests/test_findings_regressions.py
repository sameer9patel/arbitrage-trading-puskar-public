"""Regression tests for the 7 important PR #2 review findings.

Each test names the finding it pins. No network: adapter books are stubbed.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fastapi.testclient import TestClient

from app import main as main_mod
from app.backtest import Bar, run_backtest
from app.cache import SpotCache
from app.calculations import BookLevel, OrderBook
from app.oms import OMS
from app.paper import PaperAccount
from app.persistence import AatRepository


def book(symbol, bids, asks):
    return OrderBook(symbol, [BookLevel(p, q) for p, q in bids], [BookLevel(p, q) for p, q in asks])


SPOT = book("BTCUSDT", [(99_900, 5)], [(100_000, 5)])
PERP = book("BTCUSDT", [(100_500, 5)], [(100_600, 5)])


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    """Fresh singletons per test; dev mode (no token required) by default."""
    main_mod.account.positions.clear()
    main_mod.account.fills.clear()
    main_mod.account._orders.clear()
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
    # database_url intentionally left alone: conftest points it at a temp file.
    yield


@pytest.fixture()
def client():
    with TestClient(main_mod.app) as c:
        yield c


def stub_books(monkeypatch, spot=SPOT, perp=PERP):
    monkeypatch.setattr(main_mod.adapter, "fetch_book",
                        lambda symbol, market, limit=20: spot if market == "spot" else perp)


# --- Finding 1: OMS partial-leg safety ---------------------------------------

def test_partial_leg1_full_leg2_hedges_overfilled_leg2_not_false_closed_out():
    # Regression (reproduced in review): thin spot (0.01), deep perp, qty 0.1
    # used to report CLOSED_OUT with a naked 0.1 short perp and no position.
    thin_spot = book("BTCUSDT", [(99_900, 5)], [(100_000, 0.01)])
    acct = PaperAccount()
    oms = OMS(acct)
    pair = oms.execute_pair(client_order_id="p1", symbol="BTCUSDT",
                            scenario="A_LONG_SPOT_SHORT_PERP", qty=0.1,
                            spot_book=thin_spot, perp_book=PERP)
    assert pair.leg1.status == "PARTIAL" and pair.leg1.qty_filled == pytest.approx(0.01)
    assert pair.leg2.status == "FILLED"
    assert pair.state == "COMPLETE"
    assert pair.position is not None and pair.position.qty == pytest.approx(0.01)
    # Residual 0.09 of the perp short must be bought back (hedge on perp BUY).
    assert pair.hedge_fill is not None
    assert pair.hedge_fill.market == "perp" and pair.hedge_fill.side == "BUY"
    assert pair.hedge_fill.qty_filled == pytest.approx(0.09)
    assert pair.residual_unhedged_qty <= 1e-9
    assert oms.reconcile()["unhedged_pairs"] == []


def test_failed_hedge_escalates_with_residual_then_recovery_resolves():
    # Perp asks thin (0.01): leg2 SELL fills via deep bids, hedge BUY cannot.
    perp_thin_ask = book("BTCUSDT", [(100_500, 5)], [(100_600, 0.01)])
    thin_spot = book("BTCUSDT", [(99_900, 5)], [(100_000, 0.01)])
    acct = PaperAccount()
    oms = OMS(acct)
    pair = oms.execute_pair(client_order_id="p2", symbol="BTCUSDT",
                            scenario="A_LONG_SPOT_SHORT_PERP", qty=0.1,
                            spot_book=thin_spot, perp_book=perp_thin_ask)
    assert pair.state == "ESCALATED"
    assert pair.residual_unhedged_qty == pytest.approx(0.08)  # 0.09 residual - 0.01 hedged
    rec = oms.reconcile()
    assert rec["unhedged_pairs"] and rec["escalated_pairs"] == [pair.pair_id]
    # Controlled recovery with a deeper perp book hedges only the residual.
    recovered = oms.recover_unmatched(pair.pair_id, spot_book=SPOT, perp_book=PERP)
    assert recovered.state == "COMPLETE"
    assert recovered.residual_unhedged_qty <= 1e-9
    assert recovered.hedge_attempts == 2
    # Recovery on a non-escalated pair is a no-op (no blind retries).
    again = oms.recover_unmatched(pair.pair_id, spot_book=SPOT, perp_book=PERP)
    assert again.hedge_attempts == 2


def test_zero_second_leg_flattens_leg1_closed_out_no_position():
    empty_perp = book("BTCUSDT", [], [])
    acct = PaperAccount()
    oms = OMS(acct)
    pair = oms.execute_pair(client_order_id="p3", symbol="BTCUSDT",
                            scenario="A_LONG_SPOT_SHORT_PERP", qty=0.1,
                            spot_book=SPOT, perp_book=empty_perp)
    assert pair.state == "CLOSED_OUT" and pair.position is None
    assert pair.hedge_fill is not None and pair.hedge_fill.qty_filled == pytest.approx(0.1)
    assert pair.residual_unhedged_qty <= 1e-9


# --- Finding 3: Scenario-B execution gate -------------------------------------

def test_scenario_b_blocked_at_oms_and_api():
    acct = PaperAccount()
    oms = OMS(acct)
    with pytest.raises(PermissionError):
        oms.execute_pair(client_order_id="b1", symbol="BTCUSDT",
                         scenario="B_SHORT_SPOT_LONG_PERP", qty=0.1,
                         spot_book=SPOT, perp_book=PERP)  # allow_short_spot defaults False
    assert acct.positions == [] and acct.fills == []
    with pytest.raises(ValueError):
        oms.execute_pair(client_order_id="b2", symbol="BTCUSDT", scenario="NOPE",
                         qty=0.1, spot_book=SPOT, perp_book=PERP)


def test_scenario_b_blocked_via_api(client, monkeypatch):
    stub_books(monkeypatch)
    r = client.post("/api/paper/orders/pair", json={
        "client_order_id": "api-b", "symbol": "BTCUSDT", "notional_usd": 1000,
        "scenario": "B_SHORT_SPOT_LONG_PERP"})
    assert r.status_code == 403
    r2 = client.post("/api/paper/orders/pair", json={
        "client_order_id": "api-x", "symbol": "BTCUSDT", "notional_usd": 1000,
        "scenario": "WHATEVER"})
    assert r2.status_code == 422
    assert main_mod.account.positions == []


# --- Finding 2: daily-loss wiring ----------------------------------------------

def test_daily_loss_breaker_blocks_api_execution(client, monkeypatch):
    stub_books(monkeypatch)
    main_mod.risk.record_realized_pnl(-600.0)  # beyond default $500 daily limit
    assert main_mod.risk.daily_loss_circuit_breaker_tripped
    r = client.post("/api/paper/orders/pair", json={
        "client_order_id": "dl1", "symbol": "BTCUSDT", "notional_usd": 1000,
        "scenario": "A_LONG_SPOT_SHORT_PERP"})
    assert r.status_code == 403
    assert "Daily loss" in r.text
    assert main_mod.account.positions == []


def test_close_via_api_feeds_daily_pnl_once_and_decrements_counters(client, monkeypatch):
    stub_books(monkeypatch)
    r = client.post("/api/paper/orders/pair", json={
        "client_order_id": "c1", "symbol": "BTCUSDT", "notional_usd": 5000,
        "scenario": "A_LONG_SPOT_SHORT_PERP"})
    assert r.status_code == 200 and r.json()["state"] == "COMPLETE"
    assert main_mod.risk.open_positions == 1
    pos_id = r.json()["position"]["position_id"]
    # Second close must be a no-op for risk + account (finding 4 via API).
    first = client.post(f"/api/paper/positions/{pos_id}/close")
    assert first.status_code == 200 and first.json()["already_closed"] is False
    pnl_after_first = main_mod.risk.realized_pnl_today_usd
    bal_after_first = main_mod.account.balance_usd
    assert main_mod.risk.open_positions == 0
    assert main_mod.risk.allocated_capital_usd == pytest.approx(0.0)
    second = client.post(f"/api/paper/positions/{pos_id}/close")
    assert second.json()["already_closed"] is True
    assert main_mod.risk.realized_pnl_today_usd == pnl_after_first
    assert main_mod.account.balance_usd == bal_after_first


# --- Finding 4: paper double-close ----------------------------------------------

def test_double_close_never_double_books_pnl():
    acct = PaperAccount(balance_usd=100_000)
    oms = OMS(acct)
    pair = oms.execute_pair(client_order_id="d1", symbol="BTCUSDT",
                            scenario="A_LONG_SPOT_SHORT_PERP", qty=0.1,
                            spot_book=SPOT, perp_book=PERP)
    acct.apply_funding(pair.position, funding_rate=0.0001, perp_price=100_500)
    r1 = acct.close_position(pair.position, SPOT, PERP)
    bal1, realized1, fills1 = acct.balance_usd, acct.realized_pnl_usd, len(acct.fills)
    r2 = acct.close_position(pair.position, SPOT, PERP)
    assert r1["already_closed"] is False and r2["already_closed"] is True
    assert r2["net_pnl_usd"] == 0.0
    assert acct.balance_usd == bal1 and acct.realized_pnl_usd == realized1
    assert len(acct.fills) == fills1  # no new fills on second close


# --- Finding 5: fail-closed auth --------------------------------------------------

def test_auth_fails_closed_in_production_without_token(client, monkeypatch):
    monkeypatch.setattr(main_mod.settings, "environment", "production")
    monkeypatch.setattr(main_mod.settings, "admin_token", "")
    r = client.post("/api/risk/kill-switch", json={"enabled": True})
    assert r.status_code == 503
    assert main_mod.risk.kill_switch is False  # nothing was mutated


def test_auth_token_enforced_when_set(client, monkeypatch):
    monkeypatch.setattr(main_mod.settings, "admin_token", "s3cret-token")
    assert client.post("/api/risk/kill-switch", json={"enabled": True}).status_code == 401
    assert client.post("/api/risk/kill-switch", json={"enabled": True},
                       headers={"X-AAT-Token": "wrong"}).status_code == 401
    ok = client.post("/api/risk/kill-switch", json={"enabled": True},
                     headers={"X-AAT-Token": "s3cret-token"})
    assert ok.status_code == 200 and ok.json()["kill_switch"] is True


def test_production_detection_via_postgres_url():
    from app.config import Settings
    s = Settings(environment="development", database_url="postgresql+psycopg://u:p@h/db")
    assert s.is_production
    s2 = Settings(environment="production", database_url="sqlite:///./x.db")
    assert s2.is_production


# --- Finding 7: backtest infinity -------------------------------------------------

WIN_BARS = [
    Bar(0, 100.0, 101.0, 0.0),
    Bar(1, 100.0, 100.0, 0.001),
    Bar(2, 100.0, 101.0, 0.0),
    Bar(3, 100.0, 100.0, 0.0),
    Bar(4, 100.0, 100.0, 0.0),
]


def test_all_winning_backtest_profit_factor_is_null_not_inf():
    r = run_backtest(WIN_BARS, notional_usd=10_000, entry_spread_bps=15, exit_spread_bps=10)
    assert r.trades >= 1
    assert all(p > 0 for p in r.trade_pnls_usd)
    assert r.profit_factor is None
    payload = json.dumps({"profit_factor": r.profit_factor, "sharpe": r.sharpe}, allow_nan=False)
    assert "null" in payload


def test_backtest_api_all_winning_returns_200_json(client):
    bars = [{"ts_ms": b.ts_ms, "spot_price": b.spot_price, "perp_price": b.perp_price,
             "funding_rate": b.funding_rate} for b in WIN_BARS]
    r = client.post("/api/backtest/runs", json={"bars": bars, "entry_spread_bps": 15, "exit_spread_bps": 10})
    assert r.status_code == 200, r.text
    assert r.json()["profit_factor"] is None


# --- Finding 6: PostgreSQL/SQLite persistence + Redis cache -------------------------

def test_repository_roundtrip_and_restart_recovery(tmp_path):
    url = f"sqlite:///{tmp_path}/aat_test.db"
    acct = PaperAccount(balance_usd=100_000)
    oms = OMS(acct)
    pair = oms.execute_pair(client_order_id="db1", symbol="BTCUSDT",
                            scenario="A_LONG_SPOT_SHORT_PERP", qty=0.1,
                            spot_book=SPOT, perp_book=PERP)
    repo = AatRepository(url)
    assert repo.init_schema() is True
    repo.upsert_account(acct)
    repo.save_position(acct.account_id, pair.position)
    for f in acct.fills:
        repo.save_fill(acct.account_id, f)
    repo.audit("pair_executed", {"pair_id": pair.pair_id})
    repo.dispose()
    # "Restart": brand-new repository instance on the same database file.
    repo2 = AatRepository(url)
    assert repo2.init_schema() is True
    positions = repo2.load_positions(acct.account_id)
    fills = repo2.load_fills(acct.account_id)
    account_row = repo2.get_account(acct.account_id)
    assert len(positions) == 1 and positions[0]["symbol"] == "BTCUSDT"
    assert positions[0]["status"] == "OPEN"
    assert len(fills) == 2
    assert account_row is not None and account_row["account_id"] == acct.account_id
    repo2.dispose()


def test_api_persists_pair_to_repository(client, monkeypatch, tmp_path):
    stub_books(monkeypatch)
    repo = AatRepository(f"sqlite:///{tmp_path}/api.db")
    assert repo.init_schema() is True
    monkeypatch.setattr(main_mod, "repo", repo)
    r = client.post("/api/paper/orders/pair", json={
        "client_order_id": "dbapi1", "symbol": "BTCUSDT", "notional_usd": 5000,
        "scenario": "A_LONG_SPOT_SHORT_PERP"})
    assert r.status_code == 200
    fills = repo.load_fills(main_mod.account.account_id)
    assert {f["order_id"] for f in fills} >= {"dbapi1:leg1", "dbapi1:leg2"}
    assert len(repo.load_positions(main_mod.account.account_id)) == 1
    repo.dispose()


class FakeRedis:
    def __init__(self):
        self.store = {}
    def get(self, key):
        return self.store.get(key)
    def set(self, key, value, ex=None):
        self.store[key] = value
        return True
    def ping(self):
        return True


def test_cache_roundtrip_and_fail_open():
    cache = SpotCache(client=FakeRedis())
    assert cache.ping() is True
    assert cache.set("k", "v", ttl_s=5) is True
    assert cache.get("k") == "v"

    class Broken:
        def get(self, k): raise ConnectionError("down")
        def set(self, k, v, ex=None): raise ConnectionError("down")
        def ping(self): raise ConnectionError("down")
    broken = SpotCache(client=Broken())
    assert broken.get("k") is None       # fail open, never raises
    assert broken.set("k", "v") is False
    assert broken.ping() is False
    assert SpotCache().get("k") is None  # unconfigured: inert


def test_system_health_reports_persistence_and_redis_state(client):
    r = client.get("/api/system/health")
    assert r.status_code == 200
    body = r.json()
    assert "persistence_connected" in body and "redis_connected" in body
    # Local SQLite lifespan repo connects; no Redis URL in tests => not connected.
    assert body["persistence_connected"] is True
    assert body["redis_connected"] is False
