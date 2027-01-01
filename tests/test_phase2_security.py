import asyncio
import json
import math
import os
import stat
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

import pytest

import server
from backend.bot import AutoBot
from backend.coindcx_client import CoinDCXClient
from backend.delta_client import DeltaClient
from backend.executor import ExecutionEngine
from backend.ledger import LedgerManager
from backend.portfolio import PortfolioManager
from backend.risk_manager import RiskManager
from backend.security import (
    atomic_write_json,
    parse_cors_origins,
    sanitize_csv_cell,
    verify_api_tokens,
)
from backend.trading_mode import CONFIRMATION_PHRASE

TEST_TOKEN = "phase2-test-token-very-secret"


class _AsgiResponse:
    def __init__(self, status_code: int, raw_headers, body: bytes):
        self.status_code = status_code
        self.headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in raw_headers}
        self._body = body

    @property
    def text(self) -> str:
        return self._body.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self._body.decode("utf-8"))


class _AsgiTestClient:
    """Zero-dependency ASGI client running the full FastAPI/Starlette middleware stack."""

    def __init__(self, app):
        self.app = app

    def request(self, method: str, url: str, headers=None, json_body=None, raw_headers=None, **kwargs):
        if "json" in kwargs and json_body is None:
            json_body = kwargs["json"]
        parsed = urlsplit(url)
        body = b""
        req_headers = [(b"host", b"testserver")]
        if headers:
            for k, v in headers.items():
                req_headers.append((k.lower().encode("latin-1"), str(v).encode("latin-1")))
        if raw_headers:
            for k, v in raw_headers:
                req_headers.append((k.lower().encode("latin-1"), str(v).encode("latin-1")))
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            if not any(k == b"content-type" for k, _ in req_headers):
                req_headers.append((b"content-type", b"application/json"))
            req_headers.append((b"content-length", str(len(body)).encode("ascii")))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": parsed.path or "/",
            "raw_path": (parsed.path or "/").encode("latin-1"),
            "query_string": parsed.query.encode("latin-1"),
            "headers": req_headers,
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }

        sent = False
        status_code = 500
        resp_headers = []
        resp_chunks = []

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            nonlocal status_code, resp_headers
            if message["type"] == "http.response.start":
                status_code = message["status"]
                resp_headers = message.get("headers", [])
            elif message["type"] == "http.response.body":
                resp_chunks.append(message.get("body", b""))

        asyncio.run(self.app(scope, receive, send))
        return _AsgiResponse(status_code, resp_headers, b"".join(resp_chunks))

    def get(self, url: str, headers=None):
        return self.request("GET", url, headers=headers)

    def post(self, url: str, headers=None, json=None):
        return self.request("POST", url, headers=headers, json_body=json)

    def options(self, url: str, headers=None):
        return self.request("OPTIONS", url, headers=headers)


@pytest.fixture
def client():
    return _AsgiTestClient(server.app)


@pytest.fixture
def auth_headers(monkeypatch):
    monkeypatch.setenv("PUSHKAR_API_TOKEN", TEST_TOKEN)
    return {"X-API-Token": TEST_TOKEN}


# ==========================================
# 1. HARD PAPER-ONLY LOCK
# ==========================================
class TestHardPaperOnlyLock:
    def test_exchange_clients_block_live_orders_by_default(self):
        delta = DeltaClient(api_key="fake_key_12345", api_secret="fake_secret_12345")
        cdcx = CoinDCXClient(api_key="fake_key_12345", api_secret="fake_secret_12345")

        with pytest.raises(PermissionError, match="PAPER-only lock"):
            delta.place_order(product_id=1, size=1, side="buy", limit_price=100.0)

        with pytest.raises(PermissionError, match="PAPER-only lock"):
            cdcx.place_order(
                pair="B-BTC_USDT",
                side="sell",
                order_type="limit_order",
                price=100.0,
                total_quantity=1.0,
            )

    def test_executor_blocks_live_override(self, tmp_path):
        portfolio = PortfolioManager(
            ledger_manager=LedgerManager(
                ledger_file=str(tmp_path / "l.json"),
                journal_file=str(tmp_path / "j.json"),
            ),
            portfolio_file=str(tmp_path / "p.json"),
        )
        risk = RiskManager(state_file=str(tmp_path / "r.json"))
        delta = MagicMock()
        cdcx = MagicMock()
        executor = ExecutionEngine(portfolio, delta, cdcx, risk_manager=risk)

        res = executor.execute_arbitrage(
            asset="BTC",
            capital_inr=10000.0,
            leverage=2,
            opportunity={"asset": "BTC", "delta_price": 90000.0, "cdcx_price": 90010.0},
            live_override=True,
        )
        assert res["success"] is False
        assert res["error_code"] == "PAPER_ONLY_LOCK"
        delta.place_order.assert_not_called()
        cdcx.place_order.assert_not_called()

    def test_api_cannot_enable_live_via_trading_mode(self, client, auth_headers):
        res = client.post(
            "/api/trading/mode",
            headers=auth_headers,
            json={"target_mode": "LIVE", "confirmation_phrase": CONFIRMATION_PHRASE},
        )
        assert res.status_code == 403
        assert res.json()["detail"]["error_code"] == "PAPER_ONLY_LOCK"
        assert server.trading_mode_manager.get_current_mode() == "PAPER"

    def test_api_cannot_enable_live_via_config(self, client, auth_headers, tmp_path, monkeypatch):
        env_file = tmp_path / ".env"
        env_file.write_text("LIVE_TRADING_ENABLED=false\n", encoding="utf-8")
        monkeypatch.setattr(server, "ENV_PATH", str(env_file))

        res = client.post(
            "/api/config",
            headers=auth_headers,
            json={"live_trading_enabled": True},
        )
        assert res.status_code == 403
        assert res.json()["detail"]["error_code"] == "PAPER_ONLY_LOCK"
        assert "LIVE_TRADING_ENABLED=false" in env_file.read_text(encoding="utf-8")

    def test_api_trade_execute_rejects_live_mode(self, client, auth_headers):
        res = client.post(
            "/api/trade/execute",
            headers=auth_headers,
            json={"asset": "BTC", "capital_inr": 10000, "leverage": 2, "live_mode": True},
        )
        assert res.status_code == 403
        assert res.json()["detail"]["error_code"] == "PAPER_ONLY_LOCK"

    def test_api_bot_config_rejects_live_mode(self, client, auth_headers):
        res = client.post(
            "/api/bot/config",
            headers=auth_headers,
            json={"live_mode": True},
        )
        assert res.status_code == 403
        assert res.json()["detail"]["error_code"] == "PAPER_ONLY_LOCK"

    def test_risk_manager_blocks_is_live_when_paper_only(self, tmp_path):
        rm = RiskManager(state_file=str(tmp_path / "r.json"), paper_only=True)
        res = rm.validate_order("BTC", 10000.0, 2, 0, is_live=True)
        assert res["valid"] is False
        assert "PAPER-only lock" in res["reason"]


# ==========================================
# 2. API AUTHENTICATION
# ==========================================
class TestApiAuthentication:
    PROTECTED_ROUTES = [
        ("GET", "/api/bot/status"),
        ("POST", "/api/bot/toggle"),
        ("POST", "/api/bot/config"),
        ("GET", "/api/brokers/status"),
        ("GET", "/api/brokers/balances"),
        ("POST", "/api/brokers/test"),
        ("GET", "/api/trading/mode"),
        ("POST", "/api/trading/mode"),
        ("GET", "/api/trading/audit"),
        ("GET", "/api/risk/status"),
        ("POST", "/api/risk/circuit-breaker/reset"),
        ("GET", "/api/ledger/history"),
        ("GET", "/api/ledger/journal"),
        ("GET", "/api/ledger/summary"),
        ("GET", "/api/ledger/export"),
        ("GET", "/api/ledger/receipt/abc123"),
        ("DELETE", "/api/ledger/journal/2026-01-01"),
        ("GET", "/api/portfolio"),
        ("POST", "/api/portfolio/reset"),
        ("POST", "/api/trade/execute"),
        ("POST", "/api/trade/close"),
        ("POST", "/api/trade/accrue-funding"),
        ("GET", "/api/config"),
        ("POST", "/api/config"),
    ]

    def test_fails_closed_503_when_server_token_missing(self, client, monkeypatch):
        monkeypatch.delenv("PUSHKAR_API_TOKEN", raising=False)
        res = client.get("/api/portfolio")
        assert res.status_code == 503

    @pytest.mark.parametrize("method,path", PROTECTED_ROUTES)
    def test_all_protected_endpoints_reject_unauthenticated(self, client, monkeypatch, method, path):
        monkeypatch.setenv("PUSHKAR_API_TOKEN", TEST_TOKEN)
        res = client.request(method, path)
        assert res.status_code == 401
        assert "Bearer" in res.headers.get("www-authenticate", "")

    def test_accepts_x_api_token_and_bearer(self, client, monkeypatch):
        monkeypatch.setenv("PUSHKAR_API_TOKEN", TEST_TOKEN)

        r1 = client.get("/api/config", headers={"X-API-Token": TEST_TOKEN})
        assert r1.status_code == 200

        r2 = client.get("/api/config", headers={"Authorization": f"Bearer {TEST_TOKEN}"})
        assert r2.status_code == 200

    def test_rejects_wrong_and_mismatched_tokens(self, client, monkeypatch):
        monkeypatch.setenv("PUSHKAR_API_TOKEN", TEST_TOKEN)

        assert client.get("/api/config", headers={"X-API-Token": "wrong"}).status_code == 401
        assert client.get("/api/config", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.get("/api/config", headers={"Authorization": f"Basic {TEST_TOKEN}"}).status_code == 401
        # Dual-header mismatch must be rejected
        assert (
            client.get(
                "/api/config",
                headers={"X-API-Token": TEST_TOKEN, "Authorization": "Bearer wrong"},
            ).status_code
            == 401
        )

    def test_constant_time_verify_handles_non_ascii(self):
        ok, code, _ = verify_api_tokens("secret-ascii", "सही-टोकन", None)
        assert ok is False
        assert code == 401

    def test_public_endpoints_accessible_without_token(self, client, monkeypatch):
        monkeypatch.delenv("PUSHKAR_API_TOKEN", raising=False)
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/scanner/countdown").status_code == 200


# ==========================================
# 3. FASTAPI SECURITY
# ==========================================
class TestFastApiSecurity:
    def test_docs_redoc_openapi_disabled_by_default(self, client):
        assert client.get("/docs").status_code == 404
        assert client.get("/redoc").status_code == 404
        assert client.get("/openapi.json").status_code == 404

    def test_security_headers_present(self, client):
        res = client.get("/api/health")
        assert res.headers.get("x-content-type-options") == "nosniff"
        assert res.headers.get("x-frame-options") == "DENY"
        assert res.headers.get("referrer-policy") == "no-referrer"

    def test_cors_explicit_allowlist_and_blocks_wildcard(self, client):
        with pytest.raises(ValueError, match="Wildcard"):
            parse_cors_origins("*")

        evil = client.options(
            "/api/health",
            headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert evil.headers.get("access-control-allow-origin") != "*"
        assert evil.headers.get("access-control-allow-origin") != "https://evil.example"

        allowed = client.options(
            "/api/health",
            headers={
                "Origin": "http://localhost:8888",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert allowed.headers.get("access-control-allow-origin") == "http://localhost:8888"

    @pytest.mark.parametrize(
        "field,bad_value",
        [
            ("delta_api_key", "abc\nLIVE_TRADING_ENABLED=true"),
            ("delta_api_secret", "abc\r\nPUSHKAR_API_TOKEN=pwn"),
            ("coindcx_api_key", "abc\x00def"),
            ("coindcx_api_secret", "abc\tdef"),
        ],
    )
    def test_config_blocks_newline_and_control_injection(
        self, client, auth_headers, tmp_path, monkeypatch, field, bad_value
    ):
        env_file = tmp_path / ".env"
        original = "PUSHKAR_API_TOKEN=keepme\nLIVE_TRADING_ENABLED=false\n"
        env_file.write_text(original, encoding="utf-8")
        monkeypatch.setattr(server, "ENV_PATH", str(env_file))

        res = client.post("/api/config", headers=auth_headers, json={field: bad_value})
        assert res.status_code == 400
        assert env_file.read_text(encoding="utf-8") == original

    def test_config_writes_env_atomically_with_0600_mode(self, client, auth_headers, tmp_path, monkeypatch):
        env_file = tmp_path / ".env"
        env_file.write_text("PUSHKAR_API_TOKEN=keepme\nUNALLOWED_KEY=dropme\n", encoding="utf-8")
        monkeypatch.setattr(server, "ENV_PATH", str(env_file))
        monkeypatch.setattr(server.delta_client, "api_key", None)

        res = client.post("/api/config", headers=auth_headers, json={"delta_api_key": "safe_key_123"})
        assert res.status_code == 200
        text = env_file.read_text(encoding="utf-8")
        assert "DELTA_API_KEY=safe_key_123" in text
        assert "PUSHKAR_API_TOKEN=keepme" in text
        assert "UNALLOWED_KEY" not in text
        assert stat.S_IMODE(os.stat(env_file).st_mode) == 0o600
        # No leftover temp files
        assert [p.name for p in tmp_path.iterdir()] == [".env"]


# ==========================================
# 4. TRADING SAFETY
# ==========================================
class TestTradingSafety:
    def test_autobot_defaults_off_even_if_persisted_true(self, tmp_path):
        cfg_file = tmp_path / "bot_config.json"
        cfg_file.write_text(json.dumps({"enabled": True, "live_mode": True}), encoding="utf-8")

        rm = RiskManager(state_file=str(tmp_path / "risk.json"))
        bot = AutoBot(
            scanner=MagicMock(),
            executor=MagicMock(),
            portfolio=MagicMock(),
            risk_manager=rm,
            config_file=str(cfg_file),
            logs_file=str(tmp_path / "bot_logs.json"),
        )
        assert bot.running is False
        assert bot.config["enabled"] is False
        assert bot.config["live_mode"] is False

        with pytest.raises(ValueError, match="PAPER-only lock"):
            bot.update_config({"live_mode": True})

    def test_autobot_refuses_start_when_circuit_breaker_triggered(self, tmp_path):
        rm = RiskManager(state_file=str(tmp_path / "risk.json"))
        rm.trigger_circuit_breaker("Daily loss exceeded")
        bot = AutoBot(
            scanner=MagicMock(),
            executor=MagicMock(),
            portfolio=MagicMock(),
            risk_manager=rm,
            config_file=str(tmp_path / "bot_config.json"),
            logs_file=str(tmp_path / "bot_logs.json"),
        )
        assert bot.start() is False
        assert bot.running is False

    def test_risk_manager_circuit_breaker_and_emergency_halt(self, tmp_path):
        rm = RiskManager(max_daily_loss_inr=5000.0, state_file=str(tmp_path / "risk.json"))
        rm.record_pnl(-3000.0)
        assert rm.check_circuit_breaker()["circuit_breaker_triggered"] is False
        rm.record_pnl(-2500.0)
        assert rm.check_circuit_breaker()["circuit_breaker_triggered"] is True

        blocked = rm.validate_order("BTC", 5000.0, 2, 0)
        assert blocked["valid"] is False
        assert "Circuit breaker active" in blocked["reason"]

        with pytest.raises(ValueError):
            rm.record_pnl(float("nan"))

        assert rm.validate_order("ETH", math.inf, 2, 0)["valid"] is False

        # Emergency halt must survive routine circuit breaker reset
        rm.set_emergency_halt(True)
        rm.reset_circuit_breaker(clear_emergency_halt=False)
        assert rm.check_circuit_breaker()["circuit_breaker_triggered"] is False
        assert rm.check_circuit_breaker()["emergency_halt"] is True
        rm.reset_circuit_breaker(clear_emergency_halt=True)
        assert rm.check_circuit_breaker()["emergency_halt"] is False

    def test_portfolio_close_reports_pnl_to_risk_manager(self, tmp_path):
        rm = RiskManager(max_daily_loss_inr=1000.0, state_file=str(tmp_path / "risk.json"))
        lm = LedgerManager(
            ledger_file=str(tmp_path / "ledger.json"),
            journal_file=str(tmp_path / "journal.json"),
        )
        pm = PortfolioManager(
            initial_balance_inr=200000.0,
            ledger_manager=lm,
            portfolio_file=str(tmp_path / "portfolio.json"),
            risk_manager=rm,
        )
        pos = pm.open_position("BTC", 50000.0, 2, {"delta_price": 90000.0, "cdcx_price": 90000.0})
        pos["unrealized_pnl_inr"] = -1500.0
        res = pm.close_position(pos["id"])
        assert res["success"] is True
        assert rm.check_circuit_breaker()["circuit_breaker_triggered"] is True

    def test_atomic_write_json_preserves_existing_file_on_failure(self, tmp_path):
        target = tmp_path / "state.json"
        atomic_write_json(str(target), {"ok": True})
        assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True}

        with patch("backend.security.os.replace", side_effect=OSError("disk full")):
            with pytest.raises(OSError, match="disk full"):
                atomic_write_json(str(target), {"corrupt": True})

        # Existing file intact and temp file cleaned up
        assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True}
        assert [p.name for p in tmp_path.iterdir()] == ["state.json"]

    def test_csv_formula_injection_neutralized(self, tmp_path):
        assert sanitize_csv_cell("=CMD|' /C calc'!A0") == "'=CMD|' /C calc'!A0"
        assert sanitize_csv_cell("+1+1") == "'+1+1"
        assert sanitize_csv_cell("-2+3") == "'-2+3"
        assert sanitize_csv_cell("@SUM(A1:A2)") == "'@SUM(A1:A2)"
        assert sanitize_csv_cell("\t=1+1") == "'\t=1+1"
        assert sanitize_csv_cell("  =1+1") == "'  =1+1"
        # Real numeric values must remain unquoted
        assert sanitize_csv_cell(-80.5) == -80.5

        lm = LedgerManager(
            ledger_file=str(tmp_path / "l.json"),
            journal_file=str(tmp_path / "j.json"),
        )
        lm.record_entry(
            position_id="p1",
            asset="=HYPERLINK(\"http://evil\")",
            mode="PAPER",
            capital_inr=10000.0,
            leverage=2,
            spread_8h_pct=0.5,
            leg_delta={"symbol": "+BTCUSD", "side": "LONG", "entry_price": 100.0},
            leg_cdcx={"symbol": "@CDCX", "side": "SHORT", "entry_price": 100.0},
        )
        exported = lm.export_csv()
        assert "'=HYPERLINK" in exported
        assert "'+BTCUSD" in exported
        assert "'@CDCX" in exported

    def test_broker_status_uses_real_health_not_hardcoded_values(self, client, auth_headers):
        delta_down = {
            "connected": False,
            "feed_status": "DISCONNECTED",
            "broker_status": "DISCONNECTED",
            "auth_configured": False,
            "latency_ms": None,
            "error": "timeout",
            "checked_at": "2027-01-01T00:00:00+00:00",
        }
        cdcx_up = {
            "connected": True,
            "feed_status": "CONNECTED",
            "broker_status": "PUBLIC_ONLY",
            "auth_configured": False,
            "latency_ms": 123,
            "error": None,
            "checked_at": "2027-01-01T00:00:00+00:00",
        }
        with patch.object(server.delta_client, "check_health", return_value=delta_down), patch.object(
            server.coindcx_client, "check_health", return_value=cdcx_up
        ):
            res = client.get("/api/brokers/status", headers=auth_headers)
            assert res.status_code == 200
            data = res.json()
            assert data["delta"]["connected"] is False
            assert data["delta"]["feed_status"] == "DISCONNECTED"
            assert data["delta"]["latency_ms"] is None
            assert data["coindcx"]["connected"] is True
            assert data["coindcx"]["latency_ms"] == 123
            assert data["coindcx"]["broker_status"] == "PUBLIC_ONLY"

            status_res = client.get("/api/status")
            assert status_res.status_code == 200
            status_data = status_res.json()
            assert status_data["delta_india_connected"] is False
            assert status_data["coindcx_connected"] is True
            assert status_data["paper_only_lock"] is True

    def test_client_check_health_reports_disconnected_on_error(self):
        delta = DeltaClient()
        cdcx = CoinDCXClient()
        with patch.object(delta, "_request", side_effect=RuntimeError("network down")):
            h = delta.check_health(force_refresh=True)
            assert h["connected"] is False
            assert h["feed_status"] == "DISCONNECTED"
            assert h["latency_ms"] is None

        with patch.object(cdcx, "_request", side_effect=RuntimeError("network down")):
            h = cdcx.check_health(force_refresh=True)
            assert h["connected"] is False
            assert h["feed_status"] == "DISCONNECTED"
            assert h["latency_ms"] is None


# ==========================================
# 5. PHASE 2.1: FRONTEND AUTH & CADDY COMPATIBILITY
# ==========================================
class TestPhase21FrontendAndCaddyCompat:
    def test_caddy_basic_auth_with_valid_x_api_token_succeeds(self, client, monkeypatch):
        monkeypatch.setenv("PUSHKAR_API_TOKEN", TEST_TOKEN)
        res = client.get(
            "/api/config",
            headers={
                "Authorization": "Basic dXNlcjpwYXNz",
                "X-API-Token": TEST_TOKEN,
            },
        )
        assert res.status_code == 200
        assert res.json()["paper_only_lock"] is True

    def test_caddy_basic_auth_alone_never_bypasses_api_auth(self, client, monkeypatch):
        monkeypatch.setenv("PUSHKAR_API_TOKEN", TEST_TOKEN)
        res = client.get(
            "/api/config",
            headers={"Authorization": "Basic dXNlcjpwYXNz"},
        )
        assert res.status_code == 401

    def test_caddy_basic_auth_with_wrong_x_api_token_rejected(self, client, monkeypatch):
        monkeypatch.setenv("PUSHKAR_API_TOKEN", TEST_TOKEN)
        res = client.get(
            "/api/config",
            headers={
                "Authorization": "Basic dXNlcjpwYXNz",
                "X-API-Token": "wrong-token",
            },
        )
        assert res.status_code == 401

    def test_frontend_uses_apifetch_with_no_hardcoded_secrets(self):
        import re
        from pathlib import Path

        app_js = Path("frontend/app.js").read_text(encoding="utf-8")
        index_html = Path("frontend/index.html").read_text(encoding="utf-8")

        # Must not use unauthenticated window.open for CSV export
        assert 'window.open("/api/ledger/export"' not in app_js
        assert 'apiFetch("/api/ledger/export")' in app_js

        # After "// Initialization", every /api/* call must go through apiFetch
        _, after_init = app_js.split("// Initialization", 1)
        assert re.search(r'(?<!api)fetch\s*\(\s*["\'`]/api/', after_init) is None

        # Must use sessionStorage (not localStorage) and never pass token in URL query
        assert "sessionStorage" in app_js
        assert "localStorage" not in app_js
        assert "?token=" not in app_js and "&token=" not in app_js
        assert "PUSHKAR_API_TOKEN=" not in app_js

        # Auth UI elements exist and broker pills are not hardcoded CONNECTED on load
        assert 'id="apiAuthModal"' in index_html
        assert 'id="apiAuthBanner"' in index_html
        assert 'id="headerAuthBtn"' in index_html
        assert "CHECKING..." in index_html
        assert "renderBrokerPill" in app_js
        assert "paper_only_lock" in app_js

    def test_production_config_compat_missing_token(self, client, monkeypatch):
        monkeypatch.delenv("PUSHKAR_API_TOKEN", raising=False)
        # Dashboard HTML and public liveness still load cleanly so the UI can show the 503 banner
        assert client.get("/").status_code == 200
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["mode"] == "PAPER"
        assert health.json()["paper_only_lock"] is True
        # Protected endpoints fail closed with HTTP 503
        assert client.get("/api/trading/mode").status_code == 503
        assert client.get("/api/bot/status").status_code == 503
        assert client.get("/api/portfolio").status_code == 503
        assert client.get("/api/ledger/export").status_code == 503

    def test_autobot_and_paper_mode_served_safely_with_auth(self, client, auth_headers):
        mode = client.get("/api/trading/mode", headers=auth_headers)
        assert mode.status_code == 200
        mdata = mode.json()
        assert mdata["mode"] == "PAPER"
        assert mdata["is_live"] is False
        assert mdata["paper_only_lock"] is True
        assert mdata["live_eligible"] is False

        bot_status = client.get("/api/bot/status", headers=auth_headers)
        assert bot_status.status_code == 200
        bdata = bot_status.json()
        assert bdata["running"] is False
        assert bdata["config"]["enabled"] is False
        assert bdata["config"]["live_mode"] is False
        assert bdata["paper_only_lock"] is True

    def test_duplicate_auth_headers_rejected(self, client, monkeypatch):
        monkeypatch.setenv("PUSHKAR_API_TOKEN", TEST_TOKEN)
        r_dup_x = client.request(
            "GET",
            "/api/config",
            raw_headers=[("X-API-Token", TEST_TOKEN), ("X-API-Token", "evil")],
        )
        assert r_dup_x.status_code == 401

        r_dup_auth = client.request(
            "GET",
            "/api/config",
            raw_headers=[("Authorization", f"Bearer {TEST_TOKEN}"), ("Authorization", "Bearer evil")],
        )
        assert r_dup_auth.status_code == 401

    def test_global_paper_only_blocks_even_explicit_false_client(self):
        delta = DeltaClient(api_key="k", api_secret="s", paper_only=False)
        cdcx = CoinDCXClient(api_key="k", api_secret="s", paper_only=False)
        with pytest.raises(PermissionError, match="PAPER-only lock"):
            delta.place_order(product_id=1, size=1, side="buy", limit_price=100.0)
        with pytest.raises(PermissionError, match="PAPER-only lock"):
            cdcx.place_order(pair="B-BTC_USDT", side="sell", order_type="limit_order", price=100.0, total_quantity=1.0)

    def test_public_status_hides_api_keys_configured(self, client):
        with patch.object(server.delta_client, "check_health", return_value={"connected": False}), patch.object(
            server.coindcx_client, "check_health", return_value={"connected": False}
        ):
            res = client.get("/api/status")
            assert res.status_code == 200
            assert "api_keys_configured" not in res.json()

    def test_frontend_defines_and_uses_escape_html(self):
        import re
        from pathlib import Path

        app_js = Path("frontend/app.js").read_text(encoding="utf-8")
        assert "function escapeHtml(" in app_js
        # Previously hardened templates
        assert "escapeHtml(l.message)" in app_js
        assert "escapeHtml(c.name)" in app_js
        assert "escapeHtml(statusText)" in app_js
        # All 6 remaining templates: opportunities, open positions, sample opps, journal, ledger, receipt
        assert "allowedSafetyColors" in app_js
        assert "escapeHtml(o.safety_rating)" in app_js
        assert "escapeHtml(o.asset)" in app_js
        assert "escapeHtml(o.delta_symbol)" in app_js
        assert "escapeHtml(p.asset)" in app_js
        assert "escapeHtml(p.entry_time)" in app_js
        assert "escapeHtml(day.journal_note" in app_js
        assert "escapeHtml(ev.asset || 'N/A')" in app_js
        assert "escapeHtml(e.asset)" in app_js
        assert "escapeHtml(ev.notes" in app_js
        # No unsafe inline onclick="fn('${...}')" interpolations
        assert re.search(r"onclick=\"[A-Za-z0-9_]+\('\$\{", app_js) is None
        assert "data-asset=\"${escapeHtml(o.asset)}\"" in app_js
        assert "data-position-id=\"${escapeHtml(p.id)}\"" in app_js
        assert "data-date=\"${escapeHtml(day.date)}\"" in app_js
        assert "data-event-id=\"${escapeHtml(e.event_id)}\"" in app_js
