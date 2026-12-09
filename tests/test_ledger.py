import unittest
import os
import json
from backend.ledger import LedgerManager

class TestLedgerAndJournal(unittest.TestCase):
    def setUp(self):
        self.test_ledger_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "test_trade_ledger.json")
        self.test_journal_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "test_daily_journal.json")
        for p in [self.test_ledger_path, self.test_journal_path]:
            if os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass
        self.ledger_manager = LedgerManager(ledger_file=self.test_ledger_path, journal_file=self.test_journal_path)

    def tearDown(self):
        for p in [self.test_ledger_path, self.test_journal_path]:
            if os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass

    def test_record_entry_ledger(self):
        entry = self.ledger_manager.record_entry(
            position_id="test-pos-1",
            asset="BTC",
            mode="PAPER",
            capital_inr=50000.0,
            leverage=2,
            spread_8h_pct=0.45,
            leg_delta={"symbol": "BTCUSD", "side": "LONG", "entry_price": 95000.0},
            leg_cdcx={"symbol": "B-BTC_USDT", "side": "SHORT", "entry_price": 95100.0},
            entry_time_ist="2026-11-28 14:00:00 IST"
        )
        self.assertEqual(entry["event_type"], "TRADE_ENTRY")
        self.assertEqual(entry["asset"], "BTC")
        self.assertEqual(entry["capital_inr"], 50000.0)
        self.assertEqual(entry["leverage"], 2)
        self.assertEqual(entry["mode"], "PAPER")
        self.assertEqual(entry["date"], "2026-11-28")
        self.assertEqual(len(self.ledger_manager.ledger), 1)

    def test_record_funding_payout(self):
        self.ledger_manager.record_funding_accrual(
            position_id="test-pos-1",
            asset="BTC",
            mode="PAPER",
            cycle_number=1,
            spread_8h_pct=0.45,
            earned_inr=450.0,
            total_funding_inr=450.0,
            accrual_time_ist="2026-11-28 21:30:00 IST"
        )
        self.assertEqual(len(self.ledger_manager.ledger), 1)
        ev = self.ledger_manager.ledger[0]
        self.assertEqual(ev["event_type"], "FUNDING_PAYOUT")
        self.assertEqual(ev["funding_earned_inr"], 450.0)

    def test_record_exit_and_daily_journal(self):
        # Entry
        self.ledger_manager.record_entry(
            position_id="test-pos-2",
            asset="ETH",
            mode="LIVE",
            capital_inr=100000.0,
            leverage=2,
            spread_8h_pct=0.80,
            leg_delta={"symbol": "ETHUSD", "side": "LONG", "entry_price": 3500.0},
            leg_cdcx={"symbol": "B-ETH_USDT", "side": "SHORT", "entry_price": 3510.0},
            entry_time_ist="2026-11-28 09:00:00 IST"
        )
        # Funding
        self.ledger_manager.record_funding_accrual(
            position_id="test-pos-2",
            asset="ETH",
            mode="LIVE",
            cycle_number=1,
            spread_8h_pct=0.80,
            earned_inr=1600.0,
            total_funding_inr=1600.0,
            accrual_time_ist="2026-11-28 17:00:00 IST"
        )
        # Exit
        exit_ev = self.ledger_manager.record_exit(
            position_id="test-pos-2",
            asset="ETH",
            mode="LIVE",
            capital_inr=100000.0,
            leverage=2,
            entry_time_ist="2026-11-28 09:00:00 IST",
            exit_time_ist="2026-11-28 17:30:00 IST",
            funding_collected_inr=1600.0,
            unrealized_pnl_inr=50.0,
            fees_paid_inr=160.0,
            net_realized_pnl_inr=1490.0,
            exit_reason="Cycle target reached"
        )

        self.assertTrue(exit_ev["is_win"])
        self.assertEqual(exit_ev["net_realized_pnl_inr"], 1490.0)
        self.assertEqual(exit_ev["return_pct"], 1.49)

        # Check journal
        journal = self.ledger_manager.get_journal()
        self.assertEqual(len(journal), 1)
        day_record = journal[0]
        self.assertEqual(day_record["date"], "2026-11-28")
        self.assertEqual(day_record["status"], "PROFITABLE")
        self.assertEqual(day_record["winning_trades"], 1)
        self.assertEqual(day_record["win_rate_pct"], 100.0)
        self.assertEqual(day_record["net_realized_pnl_inr"], 1490.0)
        self.assertIn("Journal:", day_record["journal_note"])

    def test_ledger_filtering(self):
        self.ledger_manager.record_entry("p1", "SOL", "PAPER", 20000, 2, 0.5, {}, {}, "2026-11-27 10:00:00 IST")
        self.ledger_manager.record_entry("p2", "DOGE", "LIVE", 30000, 2, 0.6, {}, {}, "2026-11-28 11:00:00 IST")

        paper_only = self.ledger_manager.get_ledger(mode="PAPER")
        self.assertEqual(len(paper_only), 1)
        self.assertEqual(paper_only[0]["asset"], "SOL")

        live_only = self.ledger_manager.get_ledger(mode="LIVE")
        self.assertEqual(len(live_only), 1)
        self.assertEqual(live_only[0]["asset"], "DOGE")

    def test_csv_export_format(self):
        self.ledger_manager.record_entry("p1", "XRP", "PAPER", 40000, 2, 0.35, {"symbol": "XRPUSD", "side": "LONG", "entry_price": 2.2}, {}, "2026-11-28 12:00:00 IST")
        csv_text = self.ledger_manager.export_csv()
        self.assertIn("Event ID,Event Type,Timestamp IST", csv_text)
        self.assertIn("XRP", csv_text)
        self.assertIn("2026-11-28 12:00:00 IST", csv_text)

if __name__ == "__main__":
    unittest.main()
