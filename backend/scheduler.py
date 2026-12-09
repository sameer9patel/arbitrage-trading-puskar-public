import time
import threading
from datetime import datetime, timezone, timedelta
from typing import Optional
from .scanner import ArbitrageScanner
from .portfolio import PortfolioManager

IST = timezone(timedelta(hours=5, minutes=30))

class BackgroundScheduler:
    """
    Background worker that updates market feeds, monitors funding cycle intervals,
    and automatically settles funding rewards for open positions.
    """
    def __init__(self, scanner: ArbitrageScanner, portfolio: PortfolioManager, poll_interval_sec: float = 8.0):
        self.scanner = scanner
        self.portfolio = portfolio
        self.poll_interval = poll_interval_sec
        self.running = False
        self.thread: Optional[threading.Thread] = None
        self.last_settled_hour: Optional[int] = None

    def start(self):
        if self.running:
            return
        self.running = True
        self.thread = threading.Thread(target=self._run_loop, daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False

    def _run_loop(self):
        while self.running:
            try:
                # 1. Refresh scanner
                self.scanner.scan_opportunities()

                # 2. Update mark prices for open positions
                delta_perps = self.scanner.delta_client.get_perpetual_futures()
                cdcx_perps = self.scanner.coindcx_client.get_perpetual_futures()
                self.portfolio.update_positions(delta_perps, cdcx_perps)

                # 3. Check for 8-hour funding snapshot settlement
                now_utc = datetime.now(timezone.utc)
                # Funding timestamps in UTC: 00:00, 08:00, 16:00
                if now_utc.hour in (0, 8, 16) and now_utc.minute < 5:
                    if self.last_settled_hour != now_utc.hour:
                        self._settle_funding_cycle()
                        self.last_settled_hour = now_utc.hour
                elif now_utc.minute >= 5:
                    # Reset tracker for the next cycle
                    self.last_settled_hour = None

            except Exception as e:
                # Print debug error without crashing background loop
                print(f"[Scheduler Warning] Background tick error: {e}")

            time.sleep(self.poll_interval)

    def _settle_funding_cycle(self):
        """Automatically accrues funding rewards for all active hedged positions."""
        open_pos = [p for p in self.portfolio.data.get("positions", []) if p.get("status") == "OPEN"]
        for p in open_pos:
            self.portfolio.simulate_funding_accrual(p["id"])
        print(f"[Funding Cycle Settled] Processed {len(open_pos)} open positions at {datetime.now(IST).strftime('%H:%M:%S IST')}")
