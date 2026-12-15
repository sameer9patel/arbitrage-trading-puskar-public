# AAT database migrations — behavior notes (Phase 4L review)

The SQLAlchemy models in `backend/app/persistence.py` are the canonical
schema. `create_all` creates any missing tables additively
(`IF NOT EXISTS` semantics) and never alters or drops existing ones.
The `.sql` files document the same schema for operators/DBAs applying
schema manually. **All migrations are additive and backward-compatible;
no migration rewrites existing production tables or data.**

## Fresh install

Two supported paths, either yields the full schema:

1. **Application-managed (recommended):** start the backend against an
   empty database; `create_all` builds all six tables
   (`aat_paper_accounts`, `aat_paper_positions`, `aat_paper_fills`,
   `aat_funding_settlements`, `aat_paper_pairs`, `aat_audit_log`).
2. **Manual SQL:** apply `001_init.sql`, then `002_paper_fills.sql`,
   then `003_paper_pairs.sql` **in order**. Note `001` predates some
   model columns (see drift below); if bootstrapping purely from SQL,
   verify against the models or let `create_all` fill any gaps on
   first startup (it only creates missing tables, it does not add
   missing columns to existing ones — so prefer path 1).

## Existing database (production VPS)

- Do **not** re-apply `001` (its `CREATE TABLE IF NOT EXISTS` statements
  are harmless no-ops, but its column set is stale).
- `002`/`003` are safe no-ops where `create_all` already created the
  tables; applying them changes nothing.
- Deployments rely on `create_all` + application code; no manual SQL
  step is required or recommended during a deploy.

## Known drift between `001_init.sql` and current models (pre-existing)

- `aat_paper_accounts`: model also has `funding_received_usd`,
  `fees_paid_usd`, `updated_at` (001 has only id/balance/realized/created_at).
- `aat_paper_positions`: model also has `spot_side`, `perp_side`,
  `opened_at_ms` (001 uses `opened_at`/`closed_at` timestamps instead).
- `aat_audit_log`: model uses an integer autoincrement PK (001: BIGSERIAL) —
  equivalent on PostgreSQL.

These are documented, not silently "fixed" in place: changing `001`
would misrepresent what was applied historically. `002` (fills) and
`003` (pairs) match their models exactly at introduction.
