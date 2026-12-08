-- =============================================================================
-- PERF 2026-12-03 (Impacgo ERP Performance & Scalability Guide s9
-- "Slow search -> trigram")
-- Trigram index for the asset inventory search (crud.list_asset_inventory,
-- `q`). The search used to be five ILIKE '%...%' predicates OR-ed together
-- (tag / name / model / serial / type) -- a sequential scan every time. It now
-- filters on ONE concatenated expression, which this GIN gin_trgm_ops index
-- serves, and rechecks the original per-column OR on the few candidates (so
-- results are unchanged).
--
-- The expression MUST match crud.asset_search_expr() / crud.ASSET_SEARCH_INDEX_SQL
-- exactly (same columns, same order, same ' ' separator, COALESCE(col, '')):
--
--   COALESCE(asset_tag, '') || ' ' || COALESCE(asset_name, '') || ' ' || COALESCE(model, '') || ' ' || COALESCE(serial_number, '') || ' ' || COALESCE(asset_type, '')
--
-- If it drifts the planner silently falls back to a sequential scan
-- (tests/test_asset_search_trgm.py checks this file against crud).
--
-- NOT EXECUTED BY THE APP. Run with psql OUTSIDE a transaction:
--
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f 2026_12_03_asset_search_trgm.sql
--
-- Idempotent: IF NOT EXISTS everywhere, generated once per tenant schema PLUS
-- _template (so new tenants inherit it), skipped where the table is missing.
-- Requires the pg_trgm extension in public (2026_12_01_perf_indexes.sql).
-- If a CONCURRENTLY build fails it leaves an INVALID index: run the check at
-- the bottom, DROP INDEX CONCURRENTLY it, fix the cause, re-run.
-- =============================================================================

CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public;

-- 1. Trigram index on the search expression (crud.ASSET_SEARCH_INDEX_SQL).
SELECT format(d.ddl, n.nspname)
FROM pg_namespace n
CROSS JOIN (VALUES
  ('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_asset_inv_search_trgm ON %I.hcm_asset_inventory USING gin ((COALESCE(asset_tag, '''') || '' '' || COALESCE(asset_name, '''') || '' '' || COALESCE(model, '''') || '' '' || COALESCE(serial_number, '''') || '' '' || COALESCE(asset_type, '''')) public.gin_trgm_ops)', 'hcm_asset_inventory')
) AS d(ddl, tbl)
WHERE EXISTS (SELECT 1 FROM pg_tables t WHERE t.schemaname = n.nspname AND t.tablename = d.tbl)
ORDER BY n.nspname
\gexec

-- 2. Refresh planner statistics (expression indexes get their own stats).
SELECT format('ANALYZE %I.%I', t.schemaname, t.tablename)
FROM pg_tables t
WHERE t.tablename = 'hcm_asset_inventory'
ORDER BY t.schemaname, t.tablename
\gexec

-- Check: must return no rows.
SELECT n.nspname, c.relname AS invalid_index
FROM pg_index i
JOIN pg_class c ON c.oid = i.indexrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE NOT i.indisvalid;
