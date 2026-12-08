-- =============================================================================
-- PERF 2026-12-03 (Impacgo ERP Performance & Scalability Guide s3 / s9)
-- Keyset-paging indexes for the HRMS list endpoints that gained cursors
-- (X-Next-Cursor) in crud.py. Each list is
--     WHERE <company scope> [AND filters] ORDER BY <sort col> DESC, id DESC
--     [AND (<sort col>, id) < (:last_key, :last_id)] LIMIT n
-- and the index below matches that ORDER BY exactly, so page N is an index
-- range scan that stops after n rows instead of a full scan + top-N sort.
--
-- Two shapes:
--   * table has its own company_id filter -> (company_id, <sort> DESC, id DESC)
--   * company scope comes from a JOIN to core_employees / pm_projects (the
--     schema-per-tenant layout means that join is ~always true) ->
--     (<sort> DESC, id DESC), walked in order with a nested-loop join.
--
-- Deliberately NOT indexed (already served, or not worth it):
--   * hcm_attendance_records: ix (company_id, attendance_date DESC, id DESC)
--     already exists (fix_2026_09_24_db02_indexes.sql).
--   * core_employees directory: covered by 2026_12_01_perf_indexes.sql.
--   * Lists ordered by id ASC (loans, tax declarations, salary revisions,
--     asset requests, hiring requisitions, OKRs, skill ratings): the PK.
--   * hcm_salary_slips: sorted by the joined payroll_runs period, which no
--     slips index can supply. The payroll_runs period index below lets the
--     planner walk runs newest-first, fetch only those runs' slips via the
--     payroll_run_id FK index and Incremental Sort them on id (measured on
--     Infyq: 352 of 1963 slips read, 15 ms -> 1.5 ms).
--   * Small, slow-growing lists (job openings, offers, exits, interviews,
--     certifications, sprints, releases, training sessions, recovery
--     deductions): several sort on COALESCE(...) expressions with app-side
--     constants -- an expression index would silently stop matching if the
--     constant changes. Revisit if any of them grows past a few thousand rows.
--   * Per-employee (self-service) variants: the existing employee_id indexes
--     return a handful of rows per employee; sorting those is free.
--
-- NOT EXECUTED BY THE APP. Run with psql OUTSIDE a transaction:
--
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f 2026_12_03_paging_indexes.sql
--
-- Idempotent: IF NOT EXISTS everywhere, generated once per tenant schema PLUS
-- _template (so new tenants inherit them), skipped where a table is missing.
-- If a CONCURRENTLY build fails it leaves an INVALID index: run the check at
-- the bottom, DROP INDEX CONCURRENTLY it, fix the cause, re-run.
-- =============================================================================

-- 1. Paging indexes (filter + sort order of each list function).
SELECT format(d.ddl, n.nspname)
FROM pg_namespace n
CROSS JOIN (VALUES
  -- crud.list_leave_requests: company_id, ORDER BY from_date DESC, id DESC.
  -- Supersedes ix_leave_req_company_from (company_id, from_date DESC); see 2.
  ('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_leave_req_company_from_id ON %I.hcm_leave_requests (company_id, from_date DESC, id DESC)', 'hcm_leave_requests'),
  -- ... open_only=true (approval queue): the open rows are a small, scattered
  -- subset, so walking the full index would skip through the whole history.
  ('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_leave_req_open_from_id ON %I.hcm_leave_requests (company_id, from_date DESC, id DESC) WHERE status IN (''pending'', ''l1_approved'')', 'hcm_leave_requests'),
  -- crud.list_payslips: ORDER BY run period_year DESC, period_month DESC, slip id DESC
  -- (payroll_runs is the presorted outer side of the join; see header).
  ('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_payroll_run_period ON %I.hcm_payroll_runs (period_year DESC, period_month DESC, id)', 'hcm_payroll_runs'),
  -- crud.list_expense_claims / list_reimbursements: company_id, claim_date DESC, id DESC.
  ('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_exp_claim_company_date_id ON %I.hcm_expense_claims (company_id, claim_date DESC, id DESC)', 'hcm_expense_claims'),
  -- crud.list_travel_requests (company via core_employees join): from_date DESC, id DESC.
  ('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_travel_req_from_id ON %I.hcm_travel_requests (from_date DESC, id DESC)', 'hcm_travel_requests'),
  -- crud.list_document_records (company via core_employees join): uploaded_on DESC, id DESC.
  ('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_doc_rec_uploaded_id ON %I.hcm_document_records (uploaded_on DESC, id DESC)', 'hcm_document_records'),
  -- crud.list_work_entries (company via pm_projects join): entry_date DESC, id DESC.
  ('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_time_entry_date_id ON %I.pm_time_entries (entry_date DESC, id DESC)', 'pm_time_entries'),
  -- crud.list_timesheets (company via core_employees join): week_start_date DESC, id DESC.
  ('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_timesheet_week_id ON %I.pm_timesheets (week_start_date DESC, id DESC)', 'pm_timesheets'),
  -- crud.list_overtime_requests (company via core_employees join): created_at DESC, id DESC.
  ('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_ot_req_created_id ON %I.hcm_overtime_requests (created_at DESC, id DESC)', 'hcm_overtime_requests'),
  -- crud.list_regularizations (company via core_employees join): attendance_date DESC, id DESC.
  ('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_att_reg_date_id ON %I.hcm_attendance_regularizations (attendance_date DESC, id DESC)', 'hcm_attendance_regularizations'),
  -- crud.list_asset_inventory: company_id [+ status / ILIKE search], ORDER BY asset_tag, id.
  ('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_asset_inv_company_tag_id ON %I.hcm_asset_inventory (company_id, asset_tag, id)', 'hcm_asset_inventory'),
  -- crud.list_asset_assignments (company via hcm_asset_inventory join): assigned_on DESC, id DESC.
  ('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_asset_asg_assigned_id ON %I.hcm_asset_assignments (assigned_on DESC, id DESC)', 'hcm_asset_assignments'),
  -- crud.list_lifecycle_events (company via core_employees join): event_date DESC, id DESC.
  ('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_lifecycle_evt_date_id ON %I.hcm_employee_lifecycle_events (event_date DESC, id DESC)', 'hcm_employee_lifecycle_events'),
  -- crud.list_recognitions (company via core_employees join): given_on DESC, id DESC.
  ('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_recognition_given_id ON %I.hcm_recognitions (given_on DESC, id DESC)', 'hcm_recognitions')
) AS d(ddl, tbl)
WHERE EXISTS (SELECT 1 FROM pg_tables t WHERE t.schemaname = n.nspname AND t.tablename = d.tbl)
ORDER BY n.nspname
\gexec

-- 2. ix_leave_req_company_from (company_id, from_date DESC) is a strict prefix
--    of ix_leave_req_company_from_id: drop it, but only in schemas where the
--    replacement built VALID.
SELECT format('DROP INDEX CONCURRENTLY IF EXISTS %I.ix_leave_req_company_from', n.nspname)
FROM pg_namespace n
WHERE EXISTS (SELECT 1 FROM pg_class c WHERE c.relnamespace = n.oid AND c.relname = 'ix_leave_req_company_from')
  AND EXISTS (
    SELECT 1 FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid
    WHERE c.relnamespace = n.oid AND c.relname = 'ix_leave_req_company_from_id' AND i.indisvalid
  )
ORDER BY n.nspname
\gexec

-- 3. Refresh planner statistics for the tables that got new indexes.
SELECT format('ANALYZE %I.%I', t.schemaname, t.tablename)
FROM pg_tables t
WHERE t.tablename IN ('hcm_leave_requests', 'hcm_expense_claims', 'hcm_travel_requests',
                      'hcm_document_records', 'pm_time_entries', 'pm_timesheets',
                      'hcm_overtime_requests', 'hcm_attendance_regularizations',
                      'hcm_asset_inventory', 'hcm_asset_assignments',
                      'hcm_employee_lifecycle_events', 'hcm_recognitions',
                      'hcm_payroll_runs')
ORDER BY t.schemaname, t.tablename
\gexec

-- Check: must return no rows.
SELECT n.nspname, c.relname AS invalid_index
FROM pg_index i
JOIN pg_class c ON c.oid = i.indexrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE NOT i.indisvalid;
