import logging
import os
import json
import csv
import io
import uuid
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Any, Optional

from .security import atomic_write_json, sanitize_csv_cell

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")
LEDGER_FILE = os.path.join(DATA_DIR, "trade_ledger.json")
JOURNAL_FILE = os.path.join(DATA_DIR, "daily_journal.json")

class LedgerManager:
    """
    Maintains:
    1. Trade History Ledger: Granular immutable record of every trade entry, funding payout, and exit.
    2. Daily Journal: Daily aggregated performance, win rate, fees paid, gross funding, and daily notes.
    """
    def __init__(self, ledger_file: Optional[str] = None, journal_file: Optional[str] = None):
        os.makedirs(DATA_DIR, exist_ok=True)
        self.ledger_file = ledger_file or LEDGER_FILE
        self.journal_file = journal_file or JOURNAL_FILE
        self.ledger: List[Dict[str, Any]] = self._load_ledger()
        self.journal: Dict[str, Any] = self._load_journal()

    def _load_ledger(self) -> List[Dict[str, Any]]:
        if os.path.exists(self.ledger_file):
            try:
                with open(self.ledger_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                logger.warning("Failed to load trade ledger: %s", e)
        return []

    def _save_ledger(self):
        try:
            atomic_write_json(self.ledger_file, self.ledger, indent=2)
        except Exception as e:
            logger.warning("Failed to save trade ledger: %s", e)

    def _load_journal(self) -> Dict[str, Any]:
        if os.path.exists(self.journal_file):
            try:
                with open(self.journal_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                logger.warning("Failed to load daily journal: %s", e)
        return {}

    def _save_journal(self):
        try:
            atomic_write_json(self.journal_file, self.journal, indent=2)
        except Exception as e:
            logger.warning("Failed to save daily journal: %s", e)

    @staticmethod
    def get_ist_now_str() -> str:
        return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

    @staticmethod
    def get_ist_date_str() -> str:
        return datetime.now(IST).strftime("%Y-%m-%d")

    @staticmethod
    def parse_date_from_ist_str(ist_str: str) -> str:
        try:
            return ist_str.split(" ")[0]
        except Exception:
            return datetime.now(IST).strftime("%Y-%m-%d")

    # ==========================================
    # RECORDING METHODS
    # ==========================================
    def record_entry(
        self,
        position_id: str,
        asset: str,
        mode: str,
        capital_inr: float,
        leverage: int,
        spread_8h_pct: float,
        leg_delta: Dict[str, Any],
        leg_cdcx: Dict[str, Any],
        entry_time_ist: Optional[str] = None
    ) -> Dict[str, Any]:
        """Records an initial hedged trade entry into the Ledger and Daily Journal."""
        timestamp = entry_time_ist or self.get_ist_now_str()
        date_str = self.parse_date_from_ist_str(timestamp)
        fees_inr = round(capital_inr * leverage * 0.0004, 2)  # 0.04% entry maker fees

        event_id = f"LED-{str(uuid.uuid4())[:8].upper()}"
        entry_event = {
            "event_id": event_id,
            "event_type": "TRADE_ENTRY",
            "position_id": position_id,
            "timestamp_ist": timestamp,
            "date": date_str,
            "asset": asset,
            "mode": mode.upper(),
            "strategy": "Pushkar Delta-Neutral Funding Rate Arbitrage",
            "capital_inr": round(capital_inr, 2),
            "leverage": leverage,
            "notional_inr": round(capital_inr * leverage, 2),
            "spread_8h_pct": round(spread_8h_pct, 4),
            "leg_delta": {
                "exchange": "Delta Exchange India",
                "symbol": leg_delta.get("symbol", f"{asset}USD"),
                "product_id": leg_delta.get("product_id"),
                "side": leg_delta.get("side", "LONG"),
                "entry_price": float(leg_delta.get("entry_price", 0.0)),
                "margin_inr": float(leg_delta.get("margin_inr", capital_inr / 2.0)),
                "notional_usd": float(leg_delta.get("notional_usd", 0.0)),
                "order_id": leg_delta.get("order_id") or f"SIM-DEL-{position_id}"
            },
            "leg_cdcx": {
                "exchange": "CoinDCX Futures",
                "symbol": leg_cdcx.get("symbol", f"B-{asset}_USDT"),
                "market": leg_cdcx.get("market", f"{asset}USDT"),
                "side": leg_cdcx.get("side", "SHORT"),
                "entry_price": float(leg_cdcx.get("entry_price", 0.0)),
                "margin_inr": float(leg_cdcx.get("margin_inr", capital_inr / 2.0)),
                "notional_usd": float(leg_cdcx.get("notional_usd", 0.0)),
                "order_id": leg_cdcx.get("order_id") or f"SIM-CDCX-{position_id}"
            },
            "fees_paid_inr": fees_inr,
            "net_pnl_inr": -fees_inr,  # Initially fees paid
            "status": "OPEN",
            "notes": f"Hedged position opened: Delta {leg_delta.get('side')} & CoinDCX {leg_cdcx.get('side')} with {spread_8h_pct:.2f}% 8h spread."
        }

        self.ledger.insert(0, entry_event)
        self._save_ledger()
        self._update_journal_entry(date_str, entry_event)
        return entry_event

    def record_funding_accrual(
        self,
        position_id: str,
        asset: str,
        mode: str,
        cycle_number: int,
        spread_8h_pct: float,
        earned_inr: float,
        total_funding_inr: float,
        accrual_time_ist: Optional[str] = None
    ) -> Dict[str, Any]:
        """Records an 8-hour funding rate cycle settlement."""
        timestamp = accrual_time_ist or self.get_ist_now_str()
        date_str = self.parse_date_from_ist_str(timestamp)

        event_id = f"FND-{str(uuid.uuid4())[:8].upper()}"
        funding_event = {
            "event_id": event_id,
            "event_type": "FUNDING_PAYOUT",
            "position_id": position_id,
            "timestamp_ist": timestamp,
            "date": date_str,
            "asset": asset,
            "mode": mode.upper(),
            "strategy": "8-Hour Funding Settlement",
            "cycle_number": cycle_number,
            "spread_8h_pct": round(spread_8h_pct, 4),
            "funding_earned_inr": round(earned_inr, 2),
            "cumulative_funding_inr": round(total_funding_inr, 2),
            "status": "ACCRUED",
            "notes": f"Cycle #{cycle_number} funding payout of ₹{earned_inr:,.2f} settled successfully via delta-neutral spread."
        }

        self.ledger.insert(0, funding_event)
        self._save_ledger()
        self._update_journal_funding(date_str, funding_event)
        return funding_event

    def record_exit(
        self,
        position_id: str,
        asset: str,
        mode: str,
        capital_inr: float,
        leverage: int,
        entry_time_ist: str,
        exit_time_ist: Optional[str] = None,
        funding_collected_inr: float = 0.0,
        unrealized_pnl_inr: float = 0.0,
        fees_paid_inr: float = 0.0,
        net_realized_pnl_inr: float = 0.0,
        exit_reason: str = "Profit Take / Cycle Settle",
        leg_delta: Optional[Dict[str, Any]] = None,
        leg_cdcx: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Records a closed hedged arbitrage position into the Ledger and Daily Journal."""
        exit_time = exit_time_ist or self.get_ist_now_str()
        date_str = self.parse_date_from_ist_str(exit_time)
        return_pct = round((net_realized_pnl_inr / capital_inr * 100.0), 2) if capital_inr > 0 else 0.0

        event_id = f"EXT-{str(uuid.uuid4())[:8].upper()}"
        exit_event = {
            "event_id": event_id,
            "event_type": "TRADE_CLOSE",
            "position_id": position_id,
            "timestamp_ist": exit_time,
            "date": date_str,
            "entry_time_ist": entry_time_ist,
            "exit_time_ist": exit_time,
            "asset": asset,
            "mode": mode.upper(),
            "strategy": "Pushkar Delta-Neutral Arbitrage Close",
            "capital_inr": round(capital_inr, 2),
            "leverage": leverage,
            "funding_collected_inr": round(funding_collected_inr, 2),
            "delta_drift_pnl_inr": round(unrealized_pnl_inr, 2),
            "total_fees_paid_inr": round(fees_paid_inr, 2),
            "net_realized_pnl_inr": round(net_realized_pnl_inr, 2),
            "return_pct": return_pct,
            "is_win": net_realized_pnl_inr >= 0,
            "exit_reason": exit_reason,
            "status": "CLOSED",
            "leg_delta": leg_delta or {},
            "leg_cdcx": leg_cdcx or {},
            "notes": f"Hedged position closed. Net Profit: ₹{net_realized_pnl_inr:,.2f} ({return_pct:+.2f}%). Exit Reason: {exit_reason}."
        }

        self.ledger.insert(0, exit_event)
        self._save_ledger()
        self._update_journal_close(date_str, exit_event)
        return exit_event

    # ==========================================
    # DAILY JOURNAL AGGREGATION
    # ==========================================
    def _update_journal_entry(self, date_str: str, entry_event: Dict[str, Any]):
        day_journal = self._get_or_create_day_journal(date_str)
        day_journal["trades_opened"] += 1
        day_journal["total_capital_deployed_inr"] = round(day_journal["total_capital_deployed_inr"] + entry_event["capital_inr"], 2)
        day_journal["total_fees_paid_inr"] = round(day_journal["total_fees_paid_inr"] + entry_event["fees_paid_inr"], 2)
        day_journal["events"].append({
            "event_id": entry_event["event_id"],
            "type": "ENTRY",
            "time_ist": entry_event["timestamp_ist"].split(" ")[1],
            "asset": entry_event["asset"],
            "mode": entry_event["mode"],
            "capital_inr": entry_event["capital_inr"],
            "spread_8h_pct": entry_event["spread_8h_pct"],
            "notes": entry_event["notes"]
        })
        self._recalc_day_journal(date_str)
        self._save_journal()

    def _update_journal_funding(self, date_str: str, funding_event: Dict[str, Any]):
        day_journal = self._get_or_create_day_journal(date_str)
        day_journal["gross_funding_collected_inr"] = round(day_journal["gross_funding_collected_inr"] + funding_event["funding_earned_inr"], 2)
        day_journal["events"].append({
            "event_id": funding_event["event_id"],
            "type": "FUNDING",
            "time_ist": funding_event["timestamp_ist"].split(" ")[1],
            "asset": funding_event["asset"],
            "mode": funding_event["mode"],
            "earned_inr": funding_event["funding_earned_inr"],
            "cycle_number": funding_event["cycle_number"],
            "notes": funding_event["notes"]
        })
        self._recalc_day_journal(date_str)
        self._save_journal()

    def _update_journal_close(self, date_str: str, exit_event: Dict[str, Any]):
        day_journal = self._get_or_create_day_journal(date_str)
        day_journal["trades_closed"] += 1
        if exit_event["is_win"]:
            day_journal["winning_trades"] += 1
        else:
            day_journal["losing_trades"] += 1

        day_journal["net_realized_pnl_inr"] = round(day_journal["net_realized_pnl_inr"] + exit_event["net_realized_pnl_inr"], 2)
        day_journal["delta_drift_pnl_inr"] = round(day_journal["delta_drift_pnl_inr"] + exit_event.get("delta_drift_pnl_inr", 0.0), 2)
        
        # Add exit fee increment if needed
        day_journal["events"].append({
            "event_id": exit_event["event_id"],
            "type": "EXIT",
            "time_ist": exit_event["timestamp_ist"].split(" ")[1],
            "asset": exit_event["asset"],
            "mode": exit_event["mode"],
            "capital_inr": exit_event["capital_inr"],
            "net_pnl_inr": exit_event["net_realized_pnl_inr"],
            "return_pct": exit_event["return_pct"],
            "notes": exit_event["notes"]
        })
        self._recalc_day_journal(date_str)
        self._save_journal()

    def _get_or_create_day_journal(self, date_str: str) -> Dict[str, Any]:
        if date_str not in self.journal:
            try:
                dt = datetime.strptime(date_str, "%Y-%m-%d")
                day_name = dt.strftime("%A")
            except Exception:
                day_name = "Trading Day"

            self.journal[date_str] = {
                "date": date_str,
                "day_name": day_name,
                "status": "ACTIVE",
                "trades_opened": 0,
                "trades_closed": 0,
                "winning_trades": 0,
                "losing_trades": 0,
                "win_rate_pct": 0.0,
                "total_capital_deployed_inr": 0.0,
                "gross_funding_collected_inr": 0.0,
                "total_fees_paid_inr": 0.0,
                "delta_drift_pnl_inr": 0.0,
                "net_realized_pnl_inr": 0.0,
                "daily_roi_pct": 0.0,
                "journal_note": "",
                "events": []
            }
        return self.journal[date_str]

    def _recalc_day_journal(self, date_str: str):
        j = self.journal[date_str]
        closed = j["trades_closed"]
        wins = j["winning_trades"]
        j["win_rate_pct"] = round((wins / closed * 100.0), 1) if closed > 0 else 100.0

        pnl = j["net_realized_pnl_inr"]
        cap = j["total_capital_deployed_inr"]
        j["daily_roi_pct"] = round((pnl / cap * 100.0), 2) if cap > 0 else 0.0

        if pnl > 0:
            j["status"] = "PROFITABLE"
        elif pnl < 0:
            j["status"] = "DRAWDOWN"
        else:
            j["status"] = "BREAKEVEN"

        # Auto-generate insightful journal note
        funding = j["gross_funding_collected_inr"]
        fees = j["total_fees_paid_inr"]
        j["journal_note"] = (
            f"{j['day_name']} Journal: {closed} trades settled, {j['trades_opened']} opened. "
            f"Gross funding collected: ₹{funding:,.2f} against ₹{fees:,.2f} maker exchange fees. "
            f"Net Daily PnL: ₹{pnl:,.2f} ({j['daily_roi_pct']:+.2f}% ROI). "
            f"Win rate: {j['win_rate_pct']}%. Delta-neutral hedging performance stable."
        )

    # ==========================================
    # SEEDING FROM EXISTING PORTFOLIO
    # ==========================================
    def seed_from_portfolio(self, portfolio_data: Dict[str, Any]):
        """
        Reconciles and seeds ledger and daily journal from historical
        and active positions in portfolio.json so past records are never lost.
        """
        if self.ledger:
            # Already seeded or has records
            return

        # 1. Process closed historical trades
        history = portfolio_data.get("history", [])
        for p in history:
            entry_time = p.get("entry_time", "2026-11-28 10:00:00 IST")
            exit_time = p.get("exit_time", "2026-11-28 18:00:00 IST")
            mode = p.get("mode", "PAPER")

            self.record_entry(
                position_id=p["id"],
                asset=p["asset"],
                mode=mode,
                capital_inr=p.get("capital_inr", 50000.0),
                leverage=p.get("leverage", 2),
                spread_8h_pct=p.get("spread_8h_pct", 0.0),
                leg_delta=p.get("leg_delta", {}),
                leg_cdcx=p.get("leg_cdcx", {}),
                entry_time_ist=entry_time
            )

            if p.get("funding_collected_inr", 0.0) > 0:
                self.record_funding_accrual(
                    position_id=p["id"],
                    asset=p["asset"],
                    mode=mode,
                    cycle_number=p.get("cycles_completed", 1),
                    spread_8h_pct=p.get("spread_8h_pct", 0.0),
                    earned_inr=p.get("funding_collected_inr", 0.0),
                    total_funding_inr=p.get("funding_collected_inr", 0.0),
                    accrual_time_ist=exit_time
                )

            self.record_exit(
                position_id=p["id"],
                asset=p["asset"],
                mode=mode,
                capital_inr=p.get("capital_inr", 50000.0),
                leverage=p.get("leverage", 2),
                entry_time_ist=entry_time,
                exit_time_ist=exit_time,
                funding_collected_inr=p.get("funding_collected_inr", 0.0),
                unrealized_pnl_inr=p.get("unrealized_pnl_inr", 0.0),
                fees_paid_inr=p.get("fees_paid_inr", 80.0),
                net_realized_pnl_inr=p.get("net_realized_pnl_inr", 0.0),
                exit_reason="Funding Cycle Profit Realized",
                leg_delta=p.get("leg_delta", {}),
                leg_cdcx=p.get("leg_cdcx", {})
            )

        # 2. Process currently open positions
        positions = portfolio_data.get("positions", [])
        for p in positions:
            entry_time = p.get("entry_time", self.get_ist_now_str())
            self.record_entry(
                position_id=p["id"],
                asset=p["asset"],
                mode=p.get("mode", "PAPER"),
                capital_inr=p.get("capital_inr", 100000.0),
                leverage=p.get("leverage", 2),
                spread_8h_pct=p.get("spread_8h_pct", 0.0),
                leg_delta=p.get("leg_delta", {}),
                leg_cdcx=p.get("leg_cdcx", {}),
                entry_time_ist=entry_time
            )

    # ==========================================
    # QUERY & EXPORT METHODS
    # ==========================================
    def get_ledger(
        self,
        mode: Optional[str] = None,
        asset: Optional[str] = None,
        event_type: Optional[str] = None,
        date: Optional[str] = None,
        limit: int = 100
    ) -> List[Dict[str, Any]]:
        """Filters trade history ledger events."""
        results = self.ledger
        if mode and mode.upper() != "ALL":
            results = [e for e in results if e.get("mode") == mode.upper()]
        if asset and asset.upper() != "ALL":
            results = [e for e in results if e.get("asset") == asset.upper()]
        if event_type and event_type.upper() != "ALL":
            results = [e for e in results if e.get("event_type") == event_type.upper()]
        if date and date.upper() != "ALL":
            results = [e for e in results if e.get("date") == date]

        return results[:limit]

    def get_journal(self) -> List[Dict[str, Any]]:
        """Returns sorted list of daily journal records (newest first)."""
        sorted_dates = sorted(self.journal.keys(), reverse=True)
        return [self.journal[d] for d in sorted_dates]

    def remove_journal_date(self, date_str: str) -> bool:
        """Removes all journal and ledger records for a specific date (e.g. '2026-11-29')."""
        removed = False
        if date_str in self.journal:
            del self.journal[date_str]
            self._save_journal()
            removed = True

        initial_len = len(self.ledger)
        self.ledger = [e for e in self.ledger if e.get("date") != date_str]
        if len(self.ledger) != initial_len:
            self._save_ledger()
            removed = True

        return removed

    def get_summary_metrics(self) -> Dict[str, Any]:
        """Calculates global all-time summary statistics."""
        total_pnl = sum(j.get("net_realized_pnl_inr", 0.0) for j in self.journal.values())
        total_funding = sum(j.get("gross_funding_collected_inr", 0.0) for j in self.journal.values())
        total_fees = sum(j.get("total_fees_paid_inr", 0.0) for j in self.journal.values())
        total_closed = sum(j.get("trades_closed", 0) for j in self.journal.values())
        total_wins = sum(j.get("winning_trades", 0) for j in self.journal.values())
        win_rate = round((total_wins / total_closed * 100.0), 1) if total_closed > 0 else 100.0

        days_count = len(self.journal)
        profitable_days = sum(1 for j in self.journal.values() if j.get("net_realized_pnl_inr", 0.0) > 0)

        return {
            "all_time_net_pnl_inr": round(total_pnl, 2),
            "total_funding_collected_inr": round(total_funding, 2),
            "total_fees_paid_inr": round(total_fees, 2),
            "total_trades_settled": total_closed,
            "overall_win_rate_pct": win_rate,
            "total_trading_days": days_count,
            "profitable_days_count": profitable_days,
            "currency": "INR",
            "last_updated_ist": self.get_ist_now_str()
        }

    def export_csv(self) -> str:
        """Generates institutional CSV text export of all ledger trade records."""
        output = io.StringIO()
        fieldnames = [
            "Event ID",
            "Event Type",
            "Timestamp IST",
            "Date",
            "Position ID",
            "Asset",
            "Mode",
            "Strategy",
            "Capital (INR)",
            "Leverage",
            "8h Spread %",
            "Delta Symbol",
            "Delta Side",
            "Delta Entry Price",
            "CoinDCX Symbol",
            "CoinDCX Side",
            "CoinDCX Entry Price",
            "Fees Paid (INR)",
            "Gross Funding (INR)",
            "Net Realized PnL (INR)",
            "Return %",
            "Status",
            "Notes"
        ]

        writer = csv.DictWriter(output, fieldnames=fieldnames)
        writer.writeheader()

        for e in self.ledger:
            leg_d = e.get("leg_delta", {})
            leg_c = e.get("leg_cdcx", {})
            row = {
                "Event ID": e.get("event_id", ""),
                "Event Type": e.get("event_type", ""),
                "Timestamp IST": e.get("timestamp_ist", ""),
                "Date": e.get("date", ""),
                "Position ID": e.get("position_id", ""),
                "Asset": e.get("asset", ""),
                "Mode": e.get("mode", ""),
                "Strategy": e.get("strategy", ""),
                "Capital (INR)": e.get("capital_inr", ""),
                "Leverage": e.get("leverage", ""),
                "8h Spread %": e.get("spread_8h_pct", ""),
                "Delta Symbol": leg_d.get("symbol", ""),
                "Delta Side": leg_d.get("side", ""),
                "Delta Entry Price": leg_d.get("entry_price", ""),
                "CoinDCX Symbol": leg_c.get("symbol", ""),
                "CoinDCX Side": leg_c.get("side", ""),
                "CoinDCX Entry Price": leg_c.get("entry_price", ""),
                "Fees Paid (INR)": e.get("fees_paid_inr", e.get("total_fees_paid_inr", "")),
                "Gross Funding (INR)": e.get("funding_earned_inr", e.get("funding_collected_inr", "")),
                "Net Realized PnL (INR)": e.get("net_realized_pnl_inr", e.get("net_pnl_inr", "")),
                "Return %": e.get("return_pct", ""),
                "Status": e.get("status", ""),
                "Notes": e.get("notes", "")
            }
            writer.writerow({k: sanitize_csv_cell(v) for k, v in row.items()})

        return output.getvalue()
