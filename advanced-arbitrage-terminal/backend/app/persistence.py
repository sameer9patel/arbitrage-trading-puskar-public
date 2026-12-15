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
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import BigInteger, Float, Integer, String, Text, create_engine, select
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
