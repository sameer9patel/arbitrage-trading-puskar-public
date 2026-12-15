-- AAT-owned schema (database: aat). Never applied to any Pushkar database;
-- the Pushkar engine uses JSON files and has no database to migrate.
CREATE TABLE IF NOT EXISTS aat_paper_accounts (
    account_id     TEXT PRIMARY KEY,
    balance_usd    NUMERIC NOT NULL DEFAULT 100000,
    realized_pnl_usd NUMERIC NOT NULL DEFAULT 0,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS aat_paper_positions (
    position_id        TEXT PRIMARY KEY,
    account_id         TEXT NOT NULL REFERENCES aat_paper_accounts(account_id),
    symbol             TEXT NOT NULL,
    scenario           TEXT NOT NULL,
    qty                NUMERIC NOT NULL,
    spot_entry_price   NUMERIC NOT NULL,
    perp_entry_price   NUMERIC NOT NULL,
    entry_fees_usd     NUMERIC NOT NULL DEFAULT 0,
    funding_received_usd NUMERIC NOT NULL DEFAULT 0,
    status             TEXT NOT NULL DEFAULT 'OPEN',
    opened_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    closed_at          TIMESTAMPTZ
);

-- Durable funding-settlement idempotency ledger: one row per applied
-- settlement, keyed by (position_id, exchange settlement_id). Duplicate
-- protection therefore survives application restarts. settlement_id is
-- always the exchange's own settlement timestamp/unique identifier,
-- never derived from rate/price.
CREATE TABLE IF NOT EXISTS aat_funding_settlements (
    position_id   TEXT NOT NULL,
    settlement_id TEXT NOT NULL,
    account_id    TEXT NOT NULL REFERENCES aat_paper_accounts(account_id),
    funding_rate  NUMERIC NOT NULL DEFAULT 0,
    perp_price    NUMERIC NOT NULL DEFAULT 0,
    amount_usd    NUMERIC NOT NULL DEFAULT 0,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (position_id, settlement_id)
);

CREATE TABLE IF NOT EXISTS aat_audit_log (
    id         BIGSERIAL PRIMARY KEY,
    actor      TEXT NOT NULL DEFAULT 'operator',
    action     TEXT NOT NULL,
    detail     JSONB NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
