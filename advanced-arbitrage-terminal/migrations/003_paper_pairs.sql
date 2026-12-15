-- Phase 4L: durable OMS pair linkage (aat_paper_pairs). Additive only:
-- CREATE TABLE IF NOT EXISTS is a no-op on databases where SQLAlchemy
-- create_all already built the table from app/persistence.PairRow.
-- Existing tables/data are never altered by this migration.
CREATE TABLE IF NOT EXISTS aat_paper_pairs (
    pair_id               TEXT PRIMARY KEY,
    account_id            TEXT NOT NULL,
    client_order_id       TEXT NOT NULL,
    symbol                TEXT NOT NULL,
    scenario              TEXT NOT NULL,
    state                 TEXT NOT NULL DEFAULT 'PENDING',
    leg1_order_id         TEXT,
    leg2_order_id         TEXT,
    hedge_order_id        TEXT,
    position_id           TEXT,
    unmatched_qty         NUMERIC NOT NULL DEFAULT 0,
    residual_unhedged_qty NUMERIC NOT NULL DEFAULT 0,
    hedge_market          TEXT,
    hedge_side            TEXT,
    hedge_attempts        INTEGER NOT NULL DEFAULT 0,
    notes                 JSONB NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS ix_aat_paper_pairs_account ON aat_paper_pairs (account_id);
CREATE INDEX IF NOT EXISTS ix_aat_paper_pairs_client_order ON aat_paper_pairs (client_order_id);
