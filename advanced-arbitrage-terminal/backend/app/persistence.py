"""PostgreSQL persistence for AAT paper state (PR #2 finding 6).

Tables mirror `migrations/001_init.sql` (AAT-owned database `aat` only —
never any Pushkar store; the Pushkar engine has no database). SQLAlchemy
is used so the same repository runs against PostgreSQL in Docker and a
local SQLite file in tests; `create_all` creates tables if the migration
has not been applied. psycopg is imported lazily by SQLAlchemy only when
a PostgreSQL URL is actually connected — importing this module never
requires the driver.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import BigInteger, Float, Integer, String, Text, create_engine, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column
from sqlalchemy.types import JSON

log = logging.getLogger(__name__)

_JSON = JSON().with_variant(JSONB, "postgresql")


class Base(DeclarativeBase):
    pass


class AccountRow(Base):
    __tablename__ = "aat_paper_accounts"
    account_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    balance_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    realized_pnl_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    funding_received_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    fees_paid_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    updated_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(timezone.utc))


class PositionRow(Base):
    __tablename__ = "aat_paper_positions"
    position_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    account_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    scenario: Mapped[str] = mapped_column(String(64), nullable=False)
    qty: Mapped[float] = mapped_column(Float, nullable=False)
    spot_side: Mapped[str] = mapped_column(String(8), nullable=False, default="")
    perp_side: Mapped[str] = mapped_column(String(8), nullable=False, default="")
    spot_entry_price: Mapped[float] = mapped_column(Float, nullable=False)
    perp_entry_price: Mapped[float] = mapped_column(Float, nullable=False)
    entry_fees_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    funding_received_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="OPEN")
    opened_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)


class FillRow(Base):
    __tablename__ = "aat_paper_fills"
    order_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    account_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    market: Mapped[str] = mapped_column(String(8), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    qty_filled: Mapped[float] = mapped_column(Float, nullable=False)
    qty_requested: Mapped[float] = mapped_column(Float, nullable=False)
    avg_price: Mapped[float] = mapped_column(Float, nullable=False)
    fee_usd: Mapped[float] = mapped_column(Float, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)


class FundingSettlementRow(Base):
    """Durable funding-settlement idempotency ledger (funding fix).

    One row per APPLIED settlement, keyed by (position_id, settlement_id)
    where settlement_id is the exchange's own settlement timestamp/unique
    id supplied by the caller — never a server-derived rate/price hash.
    The composite PK makes duplicate protection survive restarts and is
    the durable complement of PaperAccount's in-memory key set.
    """
    __tablename__ = "aat_funding_settlements"
    position_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    settlement_id: Mapped[str] = mapped_column(String(256), primary_key=True)
    account_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    funding_rate: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    perp_price: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    amount_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(timezone.utc))


class PairRow(Base):
    """Durable OMS pair linkage (Phase 4L).

    One row per executed pair. Fill/position references are by id so the
    restored PairOrder links to the very same PaperFill/PaperPosition
    objects rebuilt during hydration — recovery after a restart therefore
    hedges only the recorded residual and can never re-execute legs
    (the restored client_order_id map short-circuits execute_pair).
    """
    __tablename__ = "aat_paper_pairs"
    pair_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    account_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    client_order_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    scenario: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    leg1_order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    leg2_order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    hedge_order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    position_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    unmatched_qty: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    residual_unhedged_qty: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    hedge_market: Mapped[str | None] = mapped_column(String(8), nullable=True)
    hedge_side: Mapped[str | None] = mapped_column(String(8), nullable=True)
    hedge_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    notes: Mapped[Any] = mapped_column(_JSON, nullable=False, default=list)


class AuditRow(Base):
    __tablename__ = "aat_audit_log"
    # Integer (rowid) autoincrements on SQLite and maps to SERIAL-ish on PG.
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor: Mapped[str] = mapped_column(String(64), nullable=False, default="operator")
    action: Mapped[str] = mapped_column(String(128), nullable=False)
    detail: Mapped[Any] = mapped_column(_JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(timezone.utc))


@dataclass
class AatRepository:
    database_url: str
    engine: Any = field(init=False, repr=False)
    connected: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        connect_args = {}
        if self.database_url.startswith("sqlite"):
            connect_args["check_same_thread"] = False
        self.engine = create_engine(
            self.database_url, future=True, connect_args=connect_args,
            pool_pre_ping=True)

    def init_schema(self) -> bool:
        try:
            Base.metadata.create_all(self.engine)
            with self.engine.connect() as conn:
                conn.exec_driver_sql("SELECT 1")
            self.connected = True
            return True
        except Exception as exc:  # DB down must not crash paper trading startup
            log.warning("AAT persistence unavailable (%s): %s", type(exc).__name__, exc)
            self.connected = False
            return False

    # --- accounts ------------------------------------------------------------
    def upsert_account(self, account) -> None:
        data = {k: asdict(account)[k] for k in
                ("account_id", "balance_usd", "realized_pnl_usd",
                 "funding_received_usd", "fees_paid_usd")}
        with Session(self.engine) as session:
            row = session.get(AccountRow, data["account_id"])
            if row is None:
                session.add(AccountRow(**data))
            else:
                for k, v in data.items():
                    setattr(row, k, v)
                row.updated_at = datetime.now(timezone.utc)
            session.commit()

    def get_account(self, account_id: str) -> dict | None:
        with Session(self.engine) as session:
            row = session.get(AccountRow, account_id)
            if row is None:
                return None
            return {c.name: getattr(row, c.name) for c in AccountRow.__table__.columns}

    def ensure_account(self, account_id: str, initial_balance_usd: float = 100_000.0) -> dict:
        """Return the account row, creating the initial row exactly once.

        Idempotent and race-safe: the primary key plus an IntegrityError
        catch guarantee concurrent first startups converge on one row, and
        an existing row is NEVER overwritten (balance/positions preserved).
        """
        with Session(self.engine) as session:
            row = session.get(AccountRow, account_id)
            if row is None:
                session.add(AccountRow(account_id=account_id,
                                       balance_usd=initial_balance_usd))
                try:
                    session.commit()
                except IntegrityError:
                    session.rollback()  # another startup won the insert
                row = session.get(AccountRow, account_id)
            return {c.name: getattr(row, c.name) for c in AccountRow.__table__.columns}

    def count_accounts(self) -> int:
        with Session(self.engine) as session:
            return int(session.scalar(select(func.count()).select_from(AccountRow)) or 0)

    # --- positions / fills -----------------------------------------------------
    def save_position(self, account_id: str, position) -> None:
        d = asdict(position)
        fields = ("position_id", "symbol", "scenario", "qty", "spot_side", "perp_side",
                  "spot_entry_price", "perp_entry_price", "entry_fees_usd",
                  "funding_received_usd", "status", "opened_at_ms")
        data = {k: d[k] for k in fields}
        data["account_id"] = account_id
        with Session(self.engine) as session:
            row = session.get(PositionRow, data["position_id"])
            if row is None:
                session.add(PositionRow(**data))
            else:
                for k, v in data.items():
                    setattr(row, k, v)
            session.commit()

    def load_positions(self, account_id: str) -> list[dict]:
        with Session(self.engine) as session:
            rows = session.scalars(
                select(PositionRow).where(PositionRow.account_id == account_id)).all()
            return [{c.name: getattr(r, c.name) for c in PositionRow.__table__.columns}
                    for r in rows]

    def save_fill(self, account_id: str, fill) -> None:
        d = asdict(fill)
        data = {k: d[k] for k in ("order_id", "symbol", "market", "side", "qty_filled",
                                  "qty_requested", "avg_price", "fee_usd", "status")}
        data["account_id"] = account_id
        with Session(self.engine) as session:
            if session.get(FillRow, data["order_id"]) is None:
                session.add(FillRow(**data))
                session.commit()

    def load_fills(self, account_id: str) -> list[dict]:
        with Session(self.engine) as session:
            rows = session.scalars(
                select(FillRow).where(FillRow.account_id == account_id)).all()
            return [{c.name: getattr(r, c.name) for c in FillRow.__table__.columns}
                    for r in rows]

    # --- OMS pairs (durable linkage; Phase 4L) ----------------------------------
    def save_pair(self, account_id: str, pair) -> None:
        data = dict(
            pair_id=pair.pair_id, account_id=account_id,
            client_order_id=pair.client_order_id, symbol=pair.symbol,
            scenario=pair.scenario, state=pair.state,
            leg1_order_id=pair.leg1.order_id if pair.leg1 else None,
            leg2_order_id=pair.leg2.order_id if pair.leg2 else None,
            hedge_order_id=pair.hedge_fill.order_id if pair.hedge_fill else None,
            position_id=pair.position.position_id if pair.position else None,
            unmatched_qty=float(pair.unmatched_qty),
            residual_unhedged_qty=float(pair.residual_unhedged_qty),
            hedge_market=pair.hedge_market, hedge_side=pair.hedge_side,
            hedge_attempts=int(pair.hedge_attempts), notes=list(pair.notes))
        with Session(self.engine) as session:
            row = session.get(PairRow, data["pair_id"])
            if row is None:
                session.add(PairRow(**data))
            else:
                for k, v in data.items():
                    setattr(row, k, v)
            session.commit()

    def load_pairs(self, account_id: str) -> list[dict]:
        with Session(self.engine) as session:
            rows = session.scalars(
                select(PairRow).where(PairRow.account_id == account_id)).all()
            return [{c.name: getattr(r, c.name) for c in PairRow.__table__.columns}
                    for r in rows]

    # --- funding settlements (durable idempotency) -----------------------------
    def funding_settlement_exists(self, position_id: str, settlement_id: str) -> bool:
        with Session(self.engine) as session:
            return session.get(FundingSettlementRow, (position_id, settlement_id)) is not None

    def record_funding_settlement(self, account_id: str, position_id: str, settlement_id: str,
                                  funding_rate: float, perp_price: float, amount_usd: float) -> bool:
        """Insert one applied settlement. Returns True if inserted, False if
        the (position_id, settlement_id) pair was already recorded."""
        with Session(self.engine) as session:
            if session.get(FundingSettlementRow, (position_id, settlement_id)) is not None:
                return False
            session.add(FundingSettlementRow(
                account_id=account_id, position_id=position_id, settlement_id=settlement_id,
                funding_rate=funding_rate, perp_price=perp_price, amount_usd=amount_usd))
            try:
                session.commit()
                return True
            except IntegrityError:
                session.rollback()
                return False

    def load_funding_settlements(self, account_id: str) -> list[dict]:
        with Session(self.engine) as session:
            rows = session.scalars(
                select(FundingSettlementRow).where(
                    FundingSettlementRow.account_id == account_id)).all()
            return [{c.name: getattr(r, c.name) for c in FundingSettlementRow.__table__.columns}
                    for r in rows]

    def load_funding_settlement_keys(self, account_id: str) -> set[str]:
        """All persisted keys as "{position_id}:{settlement_id}" (startup resync)."""
        with Session(self.engine) as session:
            rows = session.scalars(
                select(FundingSettlementRow).where(
                    FundingSettlementRow.account_id == account_id)).all()
            return {f"{r.position_id}:{r.settlement_id}" for r in rows}

    def audit(self, action: str, detail: dict | None = None, actor: str = "operator") -> None:
        with Session(self.engine) as session:
            session.add(AuditRow(actor=actor, action=action, detail=detail or {}))
            session.commit()

    def dispose(self) -> None:
        self.engine.dispose()


def hydrate_account(account, repo: AatRepository | None, account_id: str | None = None) -> bool:
    """Load durable paper-account state into `account` (Phase 4J).

    Creates the initial account row on first startup (exactly once, via
    `ensure_account`), otherwise restores balance / realized PnL / fees /
    funding plus positions, fills (including the `_orders` idempotency map,
    so a retried client order after restart cannot double-charge) and the
    durable funding-settlement keys. Returns False — leaving the in-memory
    account untouched — when no connected repository is available, so a
    database outage degrades to the legacy in-memory behaviour instead of
    crashing startup.
    """
    if repo is None or not repo.connected:
        return False
    from .paper import PaperFill, PaperPosition

    account_id = account_id or account.account_id
    row = repo.ensure_account(account_id, account.balance_usd)
    account.account_id = account_id
    account.balance_usd = float(row["balance_usd"])
    account.realized_pnl_usd = float(row["realized_pnl_usd"])
    account.funding_received_usd = float(row["funding_received_usd"])
    account.fees_paid_usd = float(row["fees_paid_usd"])
    account.positions = [
        PaperPosition(
            position_id=r["position_id"], symbol=r["symbol"], scenario=r["scenario"],
            qty=float(r["qty"]), spot_side=r["spot_side"], perp_side=r["perp_side"],
            spot_entry_price=float(r["spot_entry_price"]),
            perp_entry_price=float(r["perp_entry_price"]),
            entry_fees_usd=float(r["entry_fees_usd"]),
            opened_at_ms=int(r["opened_at_ms"]),
            funding_received_usd=float(r["funding_received_usd"]),
            status=r["status"])
        for r in repo.load_positions(account_id)
    ]
    fills = [
        PaperFill(
            order_id=r["order_id"], symbol=r["symbol"], market=r["market"],
            side=r["side"], qty_filled=float(r["qty_filled"]),
            qty_requested=float(r["qty_requested"]), avg_price=float(r["avg_price"]),
            fee_usd=float(r["fee_usd"]), status=r["status"])
        for r in repo.load_fills(account_id)
    ]
    account.fills = fills
    account._orders = {f.order_id: f for f in fills}
    account._funding_settlements.update(repo.load_funding_settlement_keys(account_id))
    # Funding reconciliation (Phase 4L, hardened in 4N P1-A): the
    # settlement ledger is written BEFORE the in-memory balance is credited
    # (endpoint record-first ordering), so the ledger is the durable truth.
    # Two independent, credit-only corrections, each applied exactly once:
    #   1. Per position: raise funding_received to max(existing, ledger sum
    #      for that position) — repairs a lost position write WITHOUT any
    #      balance effect of its own.
    #   2. Per account: delta = ledger_total - account.funding_received
    #      (both as persisted); if positive, credit balance + funding by
    #      delta — repairs a lost account write (including the window
    #      where the position was persisted but the account was not).
    # Idempotent across repeated hydration: scalars/positions are reloaded
    # from the DB at the top of every hydration and corrections are
    # persisted, so the delta is zero on every later startup. Negative
    # deltas (funding ahead of the ledger) are legitimate legacy state
    # (funding applied before the ledger existed) and are never debited.
    ledger_sums: dict[str, float] = defaultdict(float)
    ledger_total = 0.0
    for r in repo.load_funding_settlements(account_id):
        ledger_sums[r["position_id"]] += float(r["amount_usd"])
        ledger_total += float(r["amount_usd"])
    reconciled = False
    for pos in account.positions:
        raised = max(pos.funding_received_usd, ledger_sums.get(pos.position_id, 0.0))
        if raised > pos.funding_received_usd + 1e-9:
            pos.funding_received_usd = raised
            reconciled = True
            try:
                repo.save_position(account_id, pos)
            except Exception as exc:
                log.warning("AAT funding reconciliation position persist failed (%s)",
                            type(exc).__name__)
    account_delta = ledger_total - account.funding_received_usd
    if account_delta > 1e-9:
        account.funding_received_usd += account_delta
        account.balance_usd += account_delta
        reconciled = True
    if reconciled:
        try:
            repo.upsert_account(account)
        except Exception as exc:
            log.warning("AAT funding reconciliation account persist failed (%s)",
                        type(exc).__name__)
    return True


def build_repository(database_url: str) -> AatRepository | None:
    """Create + initialise the repository; None if no URL configured.

    A repository object is returned even when the DB is unreachable
    (`connected=False`) so health endpoints can report the truth.
    """
    if not database_url:
        return None
    try:
        repo = AatRepository(database_url)
    except Exception as exc:
        log.warning("AAT persistence engine unavailable (%s): %s", type(exc).__name__, exc)
        return None
    repo.init_schema()
    return repo
