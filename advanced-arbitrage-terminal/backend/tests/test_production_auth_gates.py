"""Regression tests: production auth gate on read + WebSocket surfaces.

Audit MEDIUM 1 (post-e659500): GET /api/paper/portfolio and /ws/scanner
were unauthenticated while mutating endpoints already failed closed in
production. Both now use the same _check_admin/_admin_authorized decision:
- token configured -> valid X-AAT-Token required (401 / WS close 4401)
- production + no token configured -> fail closed (503 / WS close 4503)
- local development (no token, non-production) -> open, unchanged

The frontend already sends X-AAT-Token (localStorage) on REST calls, so
the deployed UI is unaffected. Browsers cannot set WS headers, so the WS
gate also accepts the token as the first Sec-WebSocket-Protocol value.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import main as main_mod

TOKEN = "test-operator-token"


@pytest.fixture(autouse=True)
def _dev_defaults(monkeypatch):
    monkeypatch.setattr(main_mod.settings, "admin_token", "")
    monkeypatch.setattr(main_mod.settings, "environment", "development")
    yield


@pytest.fixture()
def client():
    with TestClient(main_mod.app) as c:
        yield c


# --- GET /api/paper/portfolio ---------------------------------------------------

def test_portfolio_open_in_local_development(client):
    r = client.get("/api/paper/portfolio")
    assert r.status_code == 200
    assert "balance_usd" in r.json()


def test_portfolio_requires_token_in_production(client, monkeypatch):
    monkeypatch.setattr(main_mod.settings, "admin_token", TOKEN)
    monkeypatch.setattr(main_mod.settings, "environment", "production")
    assert client.get("/api/paper/portfolio").status_code == 401
    assert client.get("/api/paper/portfolio",
                      headers={"X-AAT-Token": "wrong"}).status_code == 401
    ok = client.get("/api/paper/portfolio", headers={"X-AAT-Token": TOKEN})
    assert ok.status_code == 200 and "balance_usd" in ok.json()


def test_portfolio_fails_closed_in_production_without_token(client, monkeypatch):
    monkeypatch.setattr(main_mod.settings, "admin_token", "")
    monkeypatch.setattr(main_mod.settings, "environment", "production")
    assert client.get("/api/paper/portfolio").status_code == 503


def test_mutating_endpoint_still_gated_consistently(client, monkeypatch):
    # Existing finding-5 behaviour must be unchanged by the refactor.
    monkeypatch.setattr(main_mod.settings, "admin_token", TOKEN)
    monkeypatch.setattr(main_mod.settings, "environment", "production")
    r = client.post("/api/risk/kill-switch", json={"enabled": True})
    assert r.status_code == 401
    assert main_mod.risk.kill_switch is False


# --- WS /ws/scanner ---------------------------------------------------------------

@pytest.fixture(autouse=True)
def _stub_scan(monkeypatch):
    monkeypatch.setattr(main_mod, "scan", lambda *a, **k: [{"symbol": "BTCUSDT", "score": 1.0}])


def test_ws_open_in_local_development(client):
    with client.websocket_connect("/ws/scanner") as ws:
        msg = ws.receive_json()
    assert msg["type"] == "opportunities" and msg["data"][0]["symbol"] == "BTCUSDT"


def test_ws_rejected_in_production_without_token(client, monkeypatch):
    monkeypatch.setattr(main_mod.settings, "admin_token", TOKEN)
    monkeypatch.setattr(main_mod.settings, "environment", "production")
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws/scanner") as ws:
            ws.receive_json()
    assert exc.value.code == 4401


def test_ws_rejected_in_production_with_wrong_token(client, monkeypatch):
    monkeypatch.setattr(main_mod.settings, "admin_token", TOKEN)
    monkeypatch.setattr(main_mod.settings, "environment", "production")
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws/scanner", subprotocols=["wrong"]) as ws:
            ws.receive_json()
    assert exc.value.code == 4401


def test_ws_accepted_in_production_with_subprotocol_token(client, monkeypatch):
    monkeypatch.setattr(main_mod.settings, "admin_token", TOKEN)
    monkeypatch.setattr(main_mod.settings, "environment", "production")
    with client.websocket_connect("/ws/scanner", subprotocols=[TOKEN]) as ws:
        msg = ws.receive_json()
    assert msg["type"] == "opportunities"


def test_ws_accepted_in_production_with_header_token(client, monkeypatch):
    monkeypatch.setattr(main_mod.settings, "admin_token", TOKEN)
    monkeypatch.setattr(main_mod.settings, "environment", "production")
    with client.websocket_connect("/ws/scanner", headers={"X-AAT-Token": TOKEN}) as ws:
        msg = ws.receive_json()
    assert msg["type"] == "opportunities"


def test_ws_fails_closed_in_production_without_configured_token(client, monkeypatch):
    monkeypatch.setattr(main_mod.settings, "admin_token", "")
    monkeypatch.setattr(main_mod.settings, "environment", "production")
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws/scanner") as ws:
            ws.receive_json()
    assert exc.value.code == 4503
