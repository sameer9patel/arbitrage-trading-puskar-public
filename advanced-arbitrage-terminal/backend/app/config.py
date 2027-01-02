"""Configuration for the Advanced Arbitrage Terminal (AAT).

Isolation rules (see ../../AUDIT.md):
- AAT never reads the Pushkar engine's .env or data/ files.
- Default mode is PAPER. Live trading stays disabled unless an operator
  explicitly sets AAT_LIVE_TRADING_ENABLED=true AND provides fresh,
  product-specific exchange credentials. This build ships no live order
  placement (public-data adapters + paper broker only).
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    app_name: str = "Advanced Arbitrage Terminal"
    # PAPER by default; never auto-enabled on deploy.
    trading_mode: str = field(default_factory=lambda: os.getenv("AAT_TRADING_MODE", "PAPER").upper())
    live_trading_enabled: bool = field(default_factory=lambda: _bool("AAT_LIVE_TRADING_ENABLED", False))
    database_url: str = field(
        default_factory=lambda: os.getenv("AAT_DATABASE_URL", "sqlite:///./aat_local.db")
    )
    redis_url: str = field(default_factory=lambda: os.getenv("AAT_REDIS_URL", ""))
    # Stable identity of the singleton paper account (Phase 4J). A fixed id
    # (overridable per deployment) is what lets startup hydration find the
    # persisted row instead of minting a fresh account on every restart.
    paper_account_id: str = field(
        default_factory=lambda: os.getenv("AAT_PAPER_ACCOUNT_ID", "paper-main"))
    # Scanner freshness gate (LOW hardening): books older than this are
    # rejected in opportunity evaluation (missing/far-future timestamps
    # also rejected). <= 0 disables the gate. Default 30s suits REST
    # polling; WS feeds should tighten it.
    max_book_age_ms: int = field(default_factory=lambda: int(os.getenv("AAT_MAX_BOOK_AGE_MS", "30000")))
    # Mutating endpoints require this header when set. Never sent to a browser
    # as an exchange secret; exchange keys are never returned by the API.
    admin_token: str = field(default_factory=lambda: os.getenv("AAT_ADMIN_TOKEN", ""))
    # AAT_ENV=production (set by docker-compose) or a PostgreSQL database URL
    # marks a deployed/production process: mutating endpoints then FAIL CLOSED
    # when AAT_ADMIN_TOKEN is unset (PR #2 finding 5).
    environment: str = field(default_factory=lambda: os.getenv("AAT_ENV", "development").lower())
    host: str = field(default_factory=lambda: os.getenv("AAT_HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: int(os.getenv("AAT_PORT", "18101")))

    @property
    def is_production(self) -> bool:
        return self.environment in {"production", "prod"} or \
            self.database_url.startswith(("postgresql", "postgres"))

    def require_paper(self) -> None:
        if self.trading_mode != "PAPER" or self.live_trading_enabled:
            raise RuntimeError(
                "Live trading is not enabled in this build. AAT runs in PAPER mode only; "
                "live execution needs a separate, explicitly authorised adapter release."
            )


settings = Settings()
