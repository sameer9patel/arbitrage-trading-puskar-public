-- Phase 4J: aat_paper_fills was missing from 001_init.sql (the live table
-- was created by SQLAlchemy create_all from app/persistence.FillRow).
-- This migration brings database-managed deployments to parity.
-- CREATE TABLE IF NOT EXISTS makes it a no-op where the table already exists.
CREATE TABLE IF NOT EXISTS aat_paper_fills (
    order_id      TEXT PRIMARY KEY,
    account_id    TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    market        TEXT NOT NULL,
    side          TEXT NOT NULL,
    qty_filled    NUMERIC NOT NULL,
    qty_requested NUMERIC NOT NULL,
    avg_price     NUMERIC NOT NULL,
    fee_usd       NUMERIC NOT NULL,
    status        TEXT NOT NULL
);
