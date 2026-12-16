"""Phase 4N.2 concurrency audit stress tests.

1. Concurrent duplicate funding settlements (same settlement_id, 8 threads,
   forced thread switching): exactly one ledger record, one credit;
   balance/position funding consistent after repeated hydration.
2. Concurrent position close (8 threads): one closing execution per leg,
   realized P&L / fees / balance exactly as a single sequential close,
   risk counters decremented once.
3. Concurrent pair recovery: hedge fills once; unhedged-exposure counter
   decremented once.

Local stubbed books + temp SQLite only. PAPER only. Read-only audit:
production code changes only if a defect reproduces here.
"""
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from app import main as main_mod
from app.calculations import BookLevel, OrderBook
from app.oms import PairOrder
from app.paper import PaperAccount, PaperPosition
from app.persistence import AatRepository, hydrate_account

ACCOUNT_ID = "paper-main"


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
    main_mod.risk.unhedged_exposure_usd = 0.0
    main_mod.risk.kill_switch = False
    main_mod.risk.realized_pnl_today_usd = 0.0
    monkeypatch.setattr(main_mod.settings, "admin_token", "")
    monkeypatch.setattr(main_mod.settings, "environment", "development")
    yield
    # Teardown: leave NO state behind. Other test files' fixtures do not
    # reset every risk field (e.g. unhedged_exposure_usd), and a leftover
    # unhedged exposure would risk-block their pair submissions (403).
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


def make_repo(tmp_path):
    repo = AatRepository(f"sqlite:///{tmp_path}/aat.db")
    assert repo.init_schema() is True
    return repo


def stub_books(monkeypatch):
    monkeypatch.setattr(main_mod.adapter, "fetch_book",
                        lambda symbol, market, limit=20: SPOT if market == "spot" else PERP)


def run_concurrent(fn, n=8):
    barrier = threading.Barrier(n)

    def submit(i):
        barrier.wait(timeout=10)
        return fn(i)

    old_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)  # force frequent thread switches to expose races
    try:
        with ThreadPoolExecutor(max_workers=n) as pool:
            return list(pool.map(submit, range(n)))
    finally:
        sys.setswitchinterval(old_interval)


def seed_open_position(account, position_id="pos-4n2", qty=0.25):
    pos = PaperPosition(position_id=position_id, symbol="BTCUSDT",
                        scenario="A_LONG_SPOT_SHORT_PERP", qty=qty,
                        spot_side="BUY", perp_side="SELL",
                        spot_entry_price=100_000.0, perp_entry_price=100_500.0,
                        entry_fees_usd=0.0, status="OPEN")
    account.positions.append(pos)
    return pos


# --- 1. Concurrent duplicate funding ----------------------------------------------

def test_concurrent_duplicate_funding_settlement_with_ledger(monkeypatch, tmp_path):
    repo = make_repo(tmp_path)
    pos = seed_open_position(main_mod.account)
    repo.upsert_account(PaperAccount(account_id=ACCOUNT_ID, balance_usd=100_000.0))
    repo.save_position(ACCOUNT_ID, pos)
    monkeypatch.setattr(main_mod, "repo", repo)

    def submit(_):
        req = main_mod.FundingRequest(funding_rate=0.001, perp_price=100_000.0,
                                      settlement_id="stl-conc-1")
        return main_mod.apply_position_funding(pos.position_id, req, None)

    results = run_concurrent(submit)

    credited = [r for r in results if not r["duplicate"]]
    assert len(credited) == 1
    assert sum(r["funding_received_usd"] for r in results) == pytest.approx(25.0)
    assert len(repo.load_funding_settlements(ACCOUNT_ID)) == 1
    assert main_mod.account.balance_usd == pytest.approx(100_025.0)
    assert main_mod.account.funding_received_usd == pytest.approx(25.0)
    assert pos.funding_received_usd == pytest.approx(25.0)

    # Repeated hydration after the race: exactly-once state preserved.
    for _ in range(2):
        main_mod.account._funding_settlements.clear()
        assert hydrate_account(main_mod.account, repo, ACCOUNT_ID) is True
        assert main_mod.account.balance_usd == pytest.approx(100_025.0)
        assert main_mod.account.funding_received_usd == pytest.approx(25.0)
        assert pos.funding_received_usd == pytest.approx(25.0)
    repo.dispose()


def test_concurrent_duplicate_funding_settlement_without_repo(monkeypatch):
    """Dev-mode path (no durable ledger): in-memory dedup alone must hold."""
    monkeypatch.setattr(main_mod, "repo", None)
    pos = seed_open_position(main_mod.account)

    def submit(_):
        req = main_mod.FundingRequest(funding_rate=0.001, perp_price=100_000.0,
                                      settlement_id="stl-conc-2")
        return main_mod.apply_position_funding(pos.position_id, req, None)

    results = run_concurrent(submit)

    assert sum(r["funding_received_usd"] for r in results) == pytest.approx(25.0)
    assert main_mod.account.balance_usd == pytest.approx(100_025.0)
    assert main_mod.account.funding_received_usd == pytest.approx(25.0)
    assert pos.funding_received_usd == pytest.approx(25.0)


# --- 2. Concurrent position close ---------------------------------------------------

def make_closable(account):
    pos = PaperPosition(position_id="pos-close-4n2", symbol="BTCUSDT",
                        scenario="A_LONG_SPOT_SHORT_PERP", qty=0.05,
                        spot_side="BUY", perp_side="SELL",
                        spot_entry_price=100_000.0, perp_entry_price=100_500.0,
                        entry_fees_usd=7.77, status="OPEN")
    account.positions.append(pos)
    account.balance_usd = 100_000.0 - 7.77  # entry fees already charged at fill
    account.fees_paid_usd = 7.77
    return pos


def test_concurrent_position_close_executes_exactly_once(monkeypatch):
    stub_books(monkeypatch)
    monkeypatch.setattr(main_mod, "repo", None)  # isolate from shared conftest DB
    # Sequential reference on an identical fresh account.
    ref_account = PaperAccount(account_id=ACCOUNT_ID)
    ref_pos = make_closable(ref_account)
    ref = ref_account.close_position(ref_pos, SPOT, PERP)
    assert ref["already_closed"] is False

    pos = make_closable(main_mod.account)
    main_mod.risk.open_positions = 1
    main_mod.risk.allocated_capital_usd = pos.qty * pos.spot_entry_price

    results = run_concurrent(lambda _: main_mod.close_paper_position(pos.position_id, None))

    # Accounting identical to the single sequential close.
    assert main_mod.account.balance_usd == pytest.approx(ref_account.balance_usd)
    assert main_mod.account.realized_pnl_usd == pytest.approx(ref_account.realized_pnl_usd)
    assert main_mod.account.fees_paid_usd == pytest.approx(ref_account.fees_paid_usd)
    assert len(main_mod.account.fills) == len(ref_account.fills) == 2
    assert pos.status == "CLOSED"
    # Exactly one thread performed the close; risk state moved once.
    assert sum(1 for r in results if not r["already_closed"]) == 1
    assert main_mod.risk.open_positions == 0
    assert main_mod.risk.allocated_capital_usd == pytest.approx(0.0)
    assert main_mod.risk.realized_pnl_today_usd == pytest.approx(ref["net_pnl_usd"])


# --- 3. Concurrent pair recovery ------------------------------------------------------

def test_concurrent_recover_unmatched_hedges_and_decrements_once(monkeypatch):
    stub_books(monkeypatch)
    monkeypatch.setattr(main_mod, "repo", None)  # isolate from shared conftest DB
    pair = PairOrder(pair_id="pair-rec-4n2", client_order_id="rec-4n2",
                     symbol="BTCUSDT", scenario="A_LONG_SPOT_SHORT_PERP",
                     state="ESCALATED", residual_unhedged_qty=0.02,
                     hedge_market="spot", hedge_side="SELL", hedge_attempts=0,
                     notes=["seeded escalated pair for 4N.2 audit"])
    main_mod.oms.pairs[pair.pair_id] = pair
    main_mod.oms._by_client_id[pair.client_order_id] = pair
    ref_price = (SPOT.best_bid + PERP.best_bid) / 2
    main_mod.risk.unhedged_exposure_usd = 5_000.0

    results = run_concurrent(lambda _: main_mod.recover_pair(pair.pair_id, None))

    assert pair.state == "CLOSED_OUT"
    assert pair.residual_unhedged_qty == pytest.approx(0.0)
    hedge_fills = [f for f in main_mod.account.fills if ":hedge:" in f.order_id]
    assert len(hedge_fills) == 1
    assert sum(f.qty_filled for f in hedge_fills) == pytest.approx(0.02)
    # Counter decremented exactly once for the 0.02 BTC hedged.
    assert main_mod.risk.unhedged_exposure_usd == pytest.approx(5_000.0 - 0.02 * ref_price)
    assert all(r["state"] == "CLOSED_OUT" for r in results)


# --- 4. Phase 4R: funding vs close atomicity ------------------------------------------

def test_concurrent_funding_vs_close_no_orphaned_ledger(monkeypatch, tmp_path):
    """PR #3 review CONFIRMED finding, fixed in Phase 4R: the funding
    endpoint's dedup -> ledger-record -> apply sequence previously ran
    WITHOUT oms.lock. A close landing after the durable ledger commit but
    before apply_funding orphaned the row: recorded +25, never credited
    in-memory (apply_funding on a CLOSED position returns 0.0), and later
    hydration would credit the balance without realized/daily-PnL booking.

    Deterministic interleave: the ledger wrapper commits the real row,
    signals, then sleeps with the vulnerable window held open; the close
    thread only starts once the row is committed. With the lock wrap the
    close must wait for the credit, so funding is fully applied before the
    position closes and the close books it into net PnL exactly once.
    """
    stub_books(monkeypatch)
    repo = make_repo(tmp_path)
    monkeypatch.setattr(main_mod, "repo", repo)

    pos = seed_open_position(main_mod.account, qty=0.25)
    pos.entry_fees_usd = 10.0
    main_mod.account.balance_usd = 100_000.0 - 10.0  # entry fees charged at fill
    main_mod.account.fees_paid_usd = 10.0
    repo.upsert_account(PaperAccount(account_id=ACCOUNT_ID, balance_usd=100_000.0 - 10.0))
    repo.save_position(ACCOUNT_ID, pos)

    # Sequential close-only reference on an identical account/position.
    ref_account = PaperAccount(account_id=ACCOUNT_ID)
    ref_pos = PaperPosition(position_id=pos.position_id, symbol="BTCUSDT",
                            scenario="A_LONG_SPOT_SHORT_PERP", qty=0.25,
                            spot_side="BUY", perp_side="SELL",
                            spot_entry_price=100_000.0, perp_entry_price=100_500.0,
                            entry_fees_usd=10.0, status="OPEN")
    ref_account.positions.append(ref_pos)
    ref_account.balance_usd = 100_000.0 - 10.0
    ref_account.fees_paid_usd = 10.0
    ref = ref_account.close_position(ref_pos, SPOT, PERP)
    assert ref["already_closed"] is False

    recorded = threading.Event()
    real_record = repo.record_funding_settlement

    def slow_record(*args, **kwargs):
        result = real_record(*args, **kwargs)
        recorded.set()
        time.sleep(0.3)  # hold the vulnerable window open
        return result

    monkeypatch.setattr(repo, "record_funding_settlement", slow_record)

    outcomes = {}

    def do_funding():
        req = main_mod.FundingRequest(funding_rate=0.001, perp_price=100_000.0,
                                      settlement_id="stl-4r-1")
        outcomes["funding"] = main_mod.apply_position_funding(pos.position_id, req, None)

    def do_close():
        assert recorded.wait(timeout=10)
        outcomes["close"] = main_mod.close_paper_position(pos.position_id, None)

    t_funding = threading.Thread(target=do_funding)
    t_close = threading.Thread(target=do_close)
    t_funding.start()
    t_close.start()
    t_funding.join(timeout=15)
    t_close.join(timeout=15)
    assert not t_funding.is_alive() and not t_close.is_alive()

    # Funding credited exactly once BEFORE the close booked it.
    assert outcomes["funding"]["duplicate"] is False
    assert outcomes["funding"]["funding_received_usd"] == pytest.approx(25.0)
    assert outcomes["close"]["already_closed"] is False
    assert outcomes["close"]["funding_received_usd"] == pytest.approx(25.0)
    assert len(repo.load_funding_settlements(ACCOUNT_ID)) == 1
    assert pos.funding_received_usd == pytest.approx(25.0)
    assert main_mod.account.funding_received_usd == pytest.approx(25.0)
    # Balance = close-only reference + the one funding credit; realized
    # equals the reference (close books funding into net, not realized).
    assert main_mod.account.balance_usd == pytest.approx(ref_account.balance_usd + 25.0)
    assert main_mod.account.realized_pnl_usd == pytest.approx(ref_account.realized_pnl_usd)
    assert main_mod.risk.realized_pnl_today_usd == pytest.approx(ref["net_pnl_usd"] + 25.0)
    repo.dispose()


# --- 5. Phase 4R: risk-limit overshoot (check_new_trade inside oms.lock) -----------

class _InstrumentedRLock:
    """Test double wrapping the real OMS RLock.

    Sets `contended` (and `observed`) when a thread other than the current
    owner attempts acquisition while the lock is held. Delegates all real
    locking to the wrapped RLock, including re-entry by the owner thread
    (OMS wrappers re-enter execute_pair under the same lock)."""

    def __init__(self, real, contended, observed):
        self._real = real
        self._contended = contended
        self._observed = observed
        self._owner = None
        self._depth = 0

    def acquire(self, blocking=True, timeout=-1):
        ident = threading.get_ident()
        if self._owner is not None and self._owner != ident and self._depth > 0:
            self._contended.set()
            self._observed.set()
        acquired = self._real.acquire(blocking=blocking, timeout=timeout)
        if acquired:
            if self._owner == ident:
                self._depth += 1
            else:
                self._owner = ident
                self._depth = 1
        return acquired

    def release(self):
        ident = threading.get_ident()
        if self._owner == ident and self._depth > 0:
            self._depth -= 1
            if self._depth == 0:
                self._owner = None
        self._real.release()

    def locked(self):
        return self._real.locked()

    def __enter__(self):
        self.acquire()
        return True

    def __exit__(self, *exc):
        self.release()
        return False


def test_concurrent_distinct_pairs_respect_max_open_positions(monkeypatch):
    """Phase 4R gate-audit defect, fixed: risk.check_new_trade previously ran
    OUTSIDE oms.lock, so two concurrent DISTINCT pair submissions could both
    pass against the same stale counter and jointly exceed
    max_open_positions (reproduced in the gate audit: limit=1 yet
    open_positions=2). The check now runs inside the same lock as pair
    creation + counter increments.

    Genuinely deterministic (Phase 4R review strengthening; no reliance on
    sleep timing):
    * Thread A is gated INSIDE its check: it evaluates the real check,
      signals a_in_check, then waits on `observed` (bounded 5s).
    * Thread B is only started after a_in_check is observed.
    * Post-fix, B blocks in the instrumented lock's acquire while A still
      holds the lock; the wrapper sets `contended`+`observed` BEFORE B
      blocks, releasing A. B's check then runs after A's increment and
      fails 403. `contended.is_set()` proves B attempted acquisition while
      A was inside the critical section.
    * Pre-fix, B instead enters the check itself, evaluates it against the
      same stale counter (0), and only then releases A via `observed`.
      Both captured passes, both execute -> open_positions=2. The outcome
      is order-independent pre-fix because both pass decisions are captured
      before either thread can execute.
    * All waits/joins are timeout-bounded and threads are daemonized, so
      the test cannot deadlock or hang the suite.
    Acceptance: with max_open_positions=1, concurrent submissions open at
    most one position."""
    stub_books(monkeypatch)
    monkeypatch.setattr(main_mod, "repo", None)  # dev isolation from conftest DB
    monkeypatch.setattr(main_mod.risk.limits, "max_open_positions", 1)

    contended = threading.Event()   # B attempted lock acquire while A held it
    observed = threading.Event()    # A may proceed (set by contended acquire or B's check)
    a_in_check = threading.Event()  # A evaluated its check and is gated inside it
    calls = {"n": 0}
    calls_lock = threading.Lock()
    orig_check = main_mod.risk.check_new_trade

    def gated_check(**kwargs):
        with calls_lock:
            calls["n"] += 1
            n = calls["n"]
        result = orig_check(**kwargs)  # decision captured against current counters
        if n == 1:
            a_in_check.set()
            observed.wait(timeout=5)  # bounded: proceed regardless; asserts catch anomalies
        else:
            observed.set()  # pre-fix path: B's own check releases A
        return result

    monkeypatch.setattr(main_mod.risk, "check_new_trade", gated_check)
    monkeypatch.setattr(main_mod.oms, "_lock",
                        _InstrumentedRLock(main_mod.oms._lock, contended, observed))

    outcomes = {}

    def submit(name, cid):
        req = main_mod.PairRequest(client_order_id=cid, symbol="BTCUSDT",
                                   scenario="A_LONG_SPOT_SHORT_PERP", notional_usd=10_000.0)
        try:
            outcomes[name] = ("ok", main_mod.paper_pair(req, None)["state"])
        except Exception as exc:  # noqa: BLE001 - outcome captured for assertion
            outcomes[name] = ("err", getattr(exc, "status_code", None))

    ta = threading.Thread(target=submit, args=("a", "risk-4r-1"), daemon=True)
    ta.start()
    assert a_in_check.wait(timeout=5), "thread A never entered its risk check"
    tb = threading.Thread(target=submit, args=("b", "risk-4r-2"), daemon=True)
    tb.start()
    ta.join(timeout=10)
    tb.join(timeout=10)
    assert not ta.is_alive() and not tb.is_alive(), "submission threads did not finish"

    # Exactly one winner; the loser is risk-blocked, never executed.
    assert sorted(outcomes.values()) == [("err", 403), ("ok", "COMPLETE")]
    # Determinism proof: B contended for oms.lock while A was inside the
    # critical section (post-fix path — B never reached its check until A
    # had created the pair and incremented the counter).
    assert contended.is_set()
    assert main_mod.risk.open_positions == 1
    assert len(main_mod.account.positions) == 1
    assert len(main_mod.oms.pairs) == 1
