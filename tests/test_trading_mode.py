import unittest
import os
from unittest.mock import MagicMock, patch
import time

from backend.trading_mode import TradingModeManager, CONFIRMATION_PHRASE
from backend.risk_manager import RiskManager
from backend.portfolio import PortfolioManager
from backend.executor import ExecutionEngine
from backend.bot import AutoBot

class TestTradingModeAndSafety(unittest.TestCase):
    def setUp(self):
        self.mock_delta = MagicMock()
        self.mock_coindcx = MagicMock()
        self.mock_scanner = MagicMock()
        self.test_portfolio_file = os.path.join(os.path.dirname(__file__), "test_portfolio.json")
        self.test_ledger_file = os.path.join(os.path.dirname(__file__), "test_ledger.json")
        self.test_journal_file = os.path.join(os.path.dirname(__file__), "test_journal.json")
        self.test_risk_file = os.path.join(os.path.dirname(__file__), "test_risk_state.json")

        for f in [self.test_portfolio_file, self.test_ledger_file, self.test_journal_file, self.test_risk_file]:
            if os.path.exists(f):
                try:
                    os.remove(f)
                except Exception:
                    pass

        from backend.ledger import LedgerManager
        self.test_ledger_mgr = LedgerManager(ledger_file=self.test_ledger_file, journal_file=self.test_journal_file)

        self.portfolio = PortfolioManager(
            initial_balance_inr=200000.0,
            ledger_manager=self.test_ledger_mgr,
            portfolio_file=self.test_portfolio_file
        )
        self.portfolio.data["balance_inr"] = 200000.0
        self.portfolio.data["locked_margin_inr"] = 0.0
        self.portfolio.data["positions"] = []

        self.risk_manager = RiskManager(
            max_leverage=2,
            max_capital_per_trade_inr=100000.0,
            max_open_positions=5,
            max_daily_loss_inr=10000.0,
            state_file=self.test_risk_file
        )
        self.risk_manager.state["circuit_breaker_triggered"] = False
        self.risk_manager.state["circuit_breaker_reason"] = None
        self.risk_manager.state["emergency_halt"] = False
        self.risk_manager.state["daily_realized_loss_inr"] = 0.0

        self.mode_manager = TradingModeManager(
            delta_client=self.mock_delta,
            coindcx_client=self.mock_coindcx,
            scanner=self.mock_scanner,
            portfolio=self.portfolio,
            risk_manager=self.risk_manager
        )
        self.executor = ExecutionEngine(
            portfolio=self.portfolio,
            delta_client=self.mock_delta,
            coindcx_client=self.mock_coindcx,
            risk_manager=self.risk_manager,
            trading_mode_manager=self.mode_manager
        )

    def tearDown(self):
        for f in [
            getattr(self, "test_portfolio_file", None),
            getattr(self, "test_ledger_file", None),
            getattr(self, "test_journal_file", None),
            getattr(self, "test_risk_file", None)
        ]:
            if f and os.path.exists(f):
                try:
                    os.remove(f)
                except Exception:
                    pass

    def test_default_mode_is_always_paper(self):
        """CRITICAL: System must strictly default to PAPER mode on startup."""
        self.assertEqual(self.mode_manager.get_current_mode(), "PAPER")
        self.assertTrue(self.mode_manager.is_paper())
        self.assertFalse(self.mode_manager.is_live())

    def test_paper_mode_never_places_real_orders(self):
        """CRITICAL: In PAPER mode, real exchange place_order methods must NEVER be called."""
        opp = {
            "asset": "BTC",
            "delta_symbol": "BTCUSD",
            "delta_product_id": 1,
            "delta_price": 95000.0,
            "cdcx_symbol": "B-BTC_USDT",
            "cdcx_price": 95050.0,
            "spread_8h_pct": 0.50,
            "action": "LONG Delta + SHORT CDCX"
        }
        res = self.executor.execute_arbitrage(
            asset="BTC",
            capital_inr=20000.0,
            leverage=2,
            opportunity=opp
        )
        self.assertTrue(res["success"])
        self.assertEqual(res["mode"], "PAPER")
        # Ensure exchange APIs were untouched
        self.mock_delta.place_order.assert_not_called()
        self.mock_coindcx.place_order.assert_not_called()
        # Verify position was recorded with mode == "PAPER"
        pos = res["position"]
        self.assertEqual(pos["mode"], "PAPER")

    def test_switch_to_live_blocked_by_default_paper_only_lock(self):
        """Phase 2: Default TradingModeManager is hard-locked to PAPER-only mode."""
        self.mock_delta.api_key = "delta_live_key_12345"
        self.mock_delta.api_secret = "delta_live_secret_12345"
        self.mock_coindcx.api_key = "cdcx_live_key_12345"
        self.mock_coindcx.api_secret = "cdcx_live_secret_12345"
        self.mock_delta.get_all_tickers.return_value = [{"symbol": "BTCUSD"}] * 20
        self.mock_scanner.scan_opportunities.return_value = [{"asset": "BTC"}]

        res = self.mode_manager.switch_to_live(CONFIRMATION_PHRASE)
        self.assertFalse(res["success"])
        self.assertEqual(res["error_code"], "PAPER_ONLY_LOCK")
        self.assertEqual(self.mode_manager.get_current_mode(), "PAPER")
        self.assertTrue(self.mode_manager.is_paper())
        self.assertFalse(self.mode_manager.is_live())

    def test_switch_to_live_requires_exact_confirmation_phrase(self):
        """When unlocked explicitly in unit test, rejects switch if confirmation phrase mismatches."""
        unlocked = TradingModeManager(
            delta_client=self.mock_delta,
            coindcx_client=self.mock_coindcx,
            scanner=self.mock_scanner,
            portfolio=self.portfolio,
            risk_manager=self.risk_manager,
            allow_live_trading=True,
        )
        res_bad = unlocked.switch_to_live("yes please")
        self.assertFalse(res_bad["success"])
        self.assertEqual(res_bad["error_code"], "INVALID_CONFIRMATION_PHRASE")
        self.assertEqual(unlocked.get_current_mode(), "PAPER")

        res_empty = unlocked.switch_to_live("")
        self.assertFalse(res_empty["success"])
        self.assertEqual(unlocked.get_current_mode(), "PAPER")

    def test_switch_to_live_blocked_when_credentials_missing(self):
        """Safety checks must fail and block LIVE mode if API credentials are not set."""
        unlocked = TradingModeManager(
            delta_client=self.mock_delta,
            coindcx_client=self.mock_coindcx,
            scanner=self.mock_scanner,
            portfolio=self.portfolio,
            risk_manager=self.risk_manager,
            allow_live_trading=True,
        )
        self.mock_delta.api_key = None
        self.mock_delta.api_secret = None
        self.mock_coindcx.api_key = None
        self.mock_coindcx.api_secret = None

        res = unlocked.switch_to_live(CONFIRMATION_PHRASE)
        self.assertFalse(res["success"])
        self.assertEqual(res["error_code"], "SAFETY_CHECKS_FAILED")
        self.assertIn("Delta Exchange India API Keys", str(res["failure_reasons"]))
        self.assertEqual(unlocked.get_current_mode(), "PAPER")

    def test_switch_to_live_successful_when_all_checks_pass(self):
        """With allow_live_trading=True, enables LIVE mode only when phrase and all safety checks pass."""
        unlocked = TradingModeManager(
            delta_client=self.mock_delta,
            coindcx_client=self.mock_coindcx,
            scanner=self.mock_scanner,
            portfolio=self.portfolio,
            risk_manager=self.risk_manager,
            allow_live_trading=True,
        )
        self.mock_delta.api_key = "delta_live_key_12345"
        self.mock_delta.api_secret = "delta_live_secret_12345"
        self.mock_coindcx.api_key = "cdcx_live_key_12345"
        self.mock_coindcx.api_secret = "cdcx_live_secret_12345"
        self.mock_delta.get_all_tickers.return_value = [{"symbol": "BTCUSD"}] * 20
        self.mock_scanner.scan_opportunities.return_value = [{"asset": "BTC"}]

        res = unlocked.switch_to_live(CONFIRMATION_PHRASE)
        self.assertTrue(res["success"])
        self.assertEqual(res["current_mode"], "LIVE")
        self.assertTrue(unlocked.is_live())
        self.assertIn("WARNING: LIVE MODE ENABLES REAL TRADING", res["warning"])

    def test_switch_to_paper_halts_live_orders(self):
        """Switching from LIVE to PAPER immediately halts live orders without closing existing ones."""
        unlocked = TradingModeManager(
            delta_client=self.mock_delta,
            coindcx_client=self.mock_coindcx,
            scanner=self.mock_scanner,
            portfolio=self.portfolio,
            risk_manager=self.risk_manager,
            allow_live_trading=True,
        )
        self.mock_delta.api_key = "delta_live_key_12345"
        self.mock_delta.api_secret = "delta_live_secret_12345"
        self.mock_coindcx.api_key = "cdcx_live_key_12345"
        self.mock_coindcx.api_secret = "cdcx_live_secret_12345"
        self.mock_delta.get_all_tickers.return_value = [{"symbol": "BTCUSD"}] * 20
        self.mock_scanner.scan_opportunities.return_value = [{"asset": "BTC"}]

        unlocked.switch_to_live(CONFIRMATION_PHRASE)
        self.assertTrue(unlocked.is_live())

        # Switch back to PAPER
        res = unlocked.switch_to_paper(reason="User clicked toggle back to Paper")
        self.assertTrue(res["success"])
        self.assertEqual(res["current_mode"], "PAPER")
        self.assertTrue(unlocked.is_paper())
        self.assertFalse(unlocked.is_live())

    def test_circuit_breaker_blocks_live_trading(self):
        """If daily loss circuit breaker is triggered, LIVE mode switch is strictly blocked."""
        unlocked = TradingModeManager(
            delta_client=self.mock_delta,
            coindcx_client=self.mock_coindcx,
            scanner=self.mock_scanner,
            portfolio=self.portfolio,
            risk_manager=self.risk_manager,
            allow_live_trading=True,
        )
        self.risk_manager.trigger_circuit_breaker("Exceeded daily loss limit of 10,000 INR")

        self.mock_delta.api_key = "delta_live_key_12345"
        self.mock_delta.api_secret = "delta_live_secret_12345"
        self.mock_coindcx.api_key = "cdcx_live_key_12345"
        self.mock_coindcx.api_secret = "cdcx_live_secret_12345"
        self.mock_delta.get_all_tickers.return_value = [{"symbol": "BTCUSD"}] * 20
        self.mock_scanner.scan_opportunities.return_value = [{"asset": "BTC"}]

        res = unlocked.switch_to_live(CONFIRMATION_PHRASE)
        self.assertFalse(res["success"])
        self.assertEqual(res["error_code"], "SAFETY_CHECKS_FAILED")
        self.assertIn("Daily Loss Circuit Breaker", str(res["failure_reasons"]))
        self.assertEqual(unlocked.get_current_mode(), "PAPER")

    def test_risk_limits_enforced_in_order_execution(self):
        """Excessive leverage or capital is rejected by execution engine."""
        opp = {"asset": "BTC", "delta_price": 95000.0, "cdcx_price": 95050.0}

        # Test leverage > 2x rejected
        res = self.executor.execute_arbitrage("BTC", capital_inr=10000.0, leverage=3, opportunity=opp)
        self.assertFalse(res["success"])
        self.assertEqual(res["error_code"], "RISK_LIMIT_EXCEEDED")
        self.assertIn("exceeds maximum safety limit", res["message"])

        # Test capital > 100,000 INR rejected
        res2 = self.executor.execute_arbitrage("BTC", capital_inr=150000.0, leverage=2, opportunity=opp)
        self.assertFalse(res2["success"])
        self.assertEqual(res2["error_code"], "RISK_LIMIT_EXCEEDED")

    def test_duplicate_order_protection(self):
        """Submitting duplicate order within 10s is blocked."""
        opp = {"asset": "SOL", "delta_price": 180.0, "cdcx_price": 180.5}
        res1 = self.executor.execute_arbitrage("SOL", capital_inr=5000.0, leverage=2, opportunity=opp)
        self.assertTrue(res1["success"])

        # Immediate second order for SOL
        res2 = self.executor.execute_arbitrage("SOL", capital_inr=5000.0, leverage=2, opportunity=opp)
        self.assertFalse(res2["success"])
        self.assertEqual(res2["error_code"], "RISK_LIMIT_EXCEEDED")
        self.assertIn("Duplicate order protection", res2["message"])

    def test_audit_logs_record_mode_changes(self):
        """Mode changes must produce immutable audit log entries."""
        initial_count = len(self.mode_manager._audit_logs)
        self.mode_manager.switch_to_live("INVALID_PHRASE")
        self.assertEqual(len(self.mode_manager._audit_logs), initial_count + 1)
        last_log = self.mode_manager._audit_logs[-1]
        self.assertEqual(last_log["event"], "MODE_SWITCH_BLOCKED")
        self.assertEqual(last_log["confirmation_status"], "BLOCKED_PAPER_ONLY_LOCK")

if __name__ == "__main__":
    unittest.main()
