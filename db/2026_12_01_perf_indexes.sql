-- =============================================================================
-- PERF 2026-12-01 (Impacgo ERP Performance & Scalability Guide s3 / s9)
-- Indexes for the HRMS list / search / sort paths + every unindexed foreign key
-- on an HRMS table.
-- =============================================================================
-- NOT EXECUTED BY THE APP. Run with psql OUTSIDE a transaction (CREATE INDEX
-- CONCURRENTLY cannot run inside one); each generated statement runs on its own
-- via \gexec, so it never blocks writes on a live tenant:
--
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f 2026_12_01_perf_indexes.sql
--
-- Idempotent: IF NOT EXISTS everywhere, generated once per tenant schema PLUS
-- _template (so new tenants inherit them), skipped where a table is missing.
-- Requires the pg_trgm extension (already installed in public on test_dev).
-- If a CONCURRENTLY build fails it leaves an INVALID index: run the check at the
-- bottom, DROP INDEX CONCURRENTLY it, fix the cause, re-run.
-- =============================================================================

CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public;

-- 1. Employee directory (crud.list_employees_paginated): filters, keyset sort,
--    and trigram indexes for the ILIKE '%...%' search on code / name.
--    ix_emp_fullname_trgm MUST match crud.employee_full_name_expr().
SELECT format(d.ddl, n.nspname)
FROM pg_namespace n
CROSS JOIN (VALUES
  ('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_emp_company_status ON %I.core_employees (company_id, lower(status))', 'core_employees'),
  ('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_emp_active_name_id ON %I.core_employees (company_id, first_name, id) WHERE is_active', 'core_employees'),
  ('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_emp_code_trgm ON %I.core_employees USING gin (employee_code public.gin_trgm_ops)', 'core_employees'),
  ('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_emp_first_name_trgm ON %I.core_employees USING gin (first_name public.gin_trgm_ops)', 'core_employees'),
  ('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_emp_last_name_trgm ON %I.core_employees USING gin (last_name public.gin_trgm_ops)', 'core_employees'),
  ('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_emp_fullname_trgm ON %I.core_employees USING gin (btrim((first_name || '' '') || COALESCE(last_name, '''')) public.gin_trgm_ops)', 'core_employees')
) AS d(ddl, tbl)
WHERE EXISTS (SELECT 1 FROM pg_tables t WHERE t.schemaname = n.nspname AND t.tablename = d.tbl)
ORDER BY n.nspname
\gexec

-- 2. Every single-column foreign key on an HRMS table (app/models.py) whose
--    column is not the leading column of any index (joins + ON DELETE checks
--    otherwise scan the referencing table). Composite FKs are left alone.
WITH hrms_tables(tbl) AS (VALUES
    ('core_approval_actions'),
    ('core_approval_requests'),
    ('core_approval_workflow_steps'),
    ('core_approval_workflows'),
    ('core_attachments'),
    ('core_audit_logs'),
    ('core_bands'),
    ('core_branches'),
    ('core_business_units'),
    ('core_companies'),
    ('core_company_menu_items'),
    ('core_company_modules'),
    ('core_company_settings'),
    ('core_contacts'),
    ('core_custom_module_assignments'),
    ('core_custom_module_records'),
    ('core_custom_modules'),
    ('core_customers'),
    ('core_department_hr_representatives'),
    ('core_departments'),
    ('core_designation_permissions'),
    ('core_designations'),
    ('core_email_logs'),
    ('core_employee_access_grants'),
    ('core_employee_permissions'),
    ('core_employees'),
    ('core_field_rules'),
    ('core_hierarchy_role_bindings'),
    ('core_integrations'),
    ('core_notification_preferences'),
    ('core_notifications'),
    ('core_number_series'),
    ('core_permissions'),
    ('core_role_permissions'),
    ('core_roles'),
    ('core_sub_departments'),
    ('core_user_roles'),
    ('core_users'),
    ('fin_fiscal_years'),
    ('hcm_agreement_acceptances'),
    ('hcm_agreement_templates'),
    ('hcm_appointment_letter_templates'),
    ('hcm_appointment_letters'),
    ('hcm_appraisal_cycles'),
    ('hcm_appraisals'),
    ('hcm_asset_assignments'),
    ('hcm_asset_images'),
    ('hcm_asset_inventory'),
    ('hcm_asset_recovery_deductions'),
    ('hcm_asset_requests'),
    ('hcm_attendance_records'),
    ('hcm_attendance_regularizations'),
    ('hcm_attendance_sessions'),
    ('hcm_benefit_categories'),
    ('hcm_benefit_category_assignments'),
    ('hcm_benefit_category_items'),
    ('hcm_break_records'),
    ('hcm_candidate_portal_links'),
    ('hcm_candidates'),
    ('hcm_celebration_log'),
    ('hcm_certifications'),
    ('hcm_company_okrs'),
    ('hcm_compliance_exceptions'),
    ('hcm_compliance_runs'),
    ('hcm_compliance_settings'),
    ('hcm_custom_field_values'),
    ('hcm_custom_fields'),
    ('hcm_document_records'),
    ('hcm_email_templates'),
    ('hcm_employee_advances'),
    ('hcm_employee_benefits'),
    ('hcm_employee_document_meta'),
    ('hcm_employee_education'),
    ('hcm_employee_experience_summary'),
    ('hcm_employee_lifecycle_events'),
    ('hcm_employee_prior_experience'),
    ('hcm_employee_rate_history'),
    ('hcm_employee_skill_ratings'),
    ('hcm_employee_skills'),
    ('hcm_exit_checklist_items'),
    ('hcm_exit_letter_html_templates'),
    ('hcm_exit_letters'),
    ('hcm_exit_requests'),
    ('hcm_expense_claim_advances'),
    ('hcm_expense_claim_lines'),
    ('hcm_expense_claim_taxes'),
    ('hcm_expense_claim_types'),
    ('hcm_expense_claims'),
    ('hcm_final_settlement_lines'),
    ('hcm_final_settlements'),
    ('hcm_finance_link_settings'),
    ('hcm_finance_outbox'),
    ('hcm_form_field_options'),
    ('hcm_form_field_settings'),
    ('hcm_freelancer_defaults'),
    ('hcm_goals'),
    ('hcm_hiring_requisitions'),
    ('hcm_holiday_imports'),
    ('hcm_holidays'),
    ('hcm_intern_offer_letter_html_templates'),
    ('hcm_interview_feedback'),
    ('hcm_interview_participants'),
    ('hcm_interview_round_interviewers'),
    ('hcm_interview_rounds'),
    ('hcm_interviews'),
    ('hcm_job_applications'),
    ('hcm_job_openings'),
    ('hcm_learning_document_history'),
    ('hcm_learning_documents'),
    ('hcm_learning_folders'),
    ('hcm_leave_allocations'),
    ('hcm_leave_requests'),
    ('hcm_leave_types'),
    ('hcm_leave_withdrawals'),
    ('hcm_loan_recoveries'),
    ('hcm_loans'),
    ('hcm_offer_letter_html_templates'),
    ('hcm_offers'),
    ('hcm_overtime_compensations'),
    ('hcm_overtime_requests'),
    ('hcm_overtime_settings'),
    ('hcm_payroll_arrears'),
    ('hcm_payroll_reimbursement_components'),
    ('hcm_payroll_reimbursement_inclusions'),
    ('hcm_payroll_runs'),
    ('hcm_payslip_html_templates'),
    ('hcm_policy_documents'),
    ('hcm_preboarding_documents'),
    ('hcm_preboarding_tasks'),
    ('hcm_preboardings'),
    ('hcm_recognitions'),
    ('hcm_recruitment_history'),
    ('hcm_recruitment_settings'),
    ('hcm_salary_components'),
    ('hcm_salary_revision_requests'),
    ('hcm_salary_slip_lines'),
    ('hcm_salary_slip_reimbursement_lines'),
    ('hcm_salary_slips'),
    ('hcm_salary_structure_assignment_overrides'),
    ('hcm_salary_structure_assignments'),
    ('hcm_salary_structure_lines'),
    ('hcm_salary_structures'),
    ('hcm_shift_assignments'),
    ('hcm_shift_reminders'),
    ('hcm_shifts'),
    ('hcm_tax_declarations'),
    ('hcm_training_courses'),
    ('hcm_training_enrollments'),
    ('hcm_training_sessions'),
    ('hcm_travel_costing'),
    ('hcm_travel_itinerary'),
    ('hcm_travel_requests'),
    ('hcm_variable_pay_payouts'),
    ('pm_milestones'),
    ('pm_project_budgets'),
    ('pm_project_categories'),
    ('pm_project_phases'),
    ('pm_project_roles'),
    ('pm_project_status_history'),
    ('pm_projects'),
    ('pm_resource_allocations'),
    ('pm_task_assignments'),
    ('pm_task_history'),
    ('pm_task_submissions'),
    ('pm_tasks'),
    ('pm_time_entries'),
    ('pm_timesheets')
)
SELECT format('CREATE INDEX CONCURRENTLY IF NOT EXISTS %I ON %I.%I (%I)',
              -- <= 63 chars and collision-free: truncated table_column + hash.
              left('ix_fk_' || cl.relname || '_' || a.attname, 54) || '_' || left(md5(cl.relname || '.' || a.attname), 8),
              n.nspname, cl.relname, a.attname)
FROM pg_constraint c
JOIN pg_class cl ON cl.oid = c.conrelid
JOIN pg_namespace n ON n.oid = cl.relnamespace
JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
JOIN hrms_tables h ON h.tbl = cl.relname
WHERE c.contype = 'f'
  AND array_length(c.conkey, 1) = 1
  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND NOT EXISTS (
    SELECT 1 FROM pg_index i WHERE i.indrelid = c.conrelid AND i.indkey[0] = c.conkey[1]
  )
ORDER BY n.nspname, cl.relname, a.attname
\gexec

-- Refresh planner statistics for what changed.
SELECT format('ANALYZE %I.core_employees', n.nspname)
FROM pg_namespace n
WHERE EXISTS (SELECT 1 FROM pg_tables t WHERE t.schemaname = n.nspname AND t.tablename = 'core_employees')
\gexec

-- Check: must return no rows.
SELECT n.nspname, c.relname AS invalid_index
FROM pg_index i
JOIN pg_class c ON c.oid = i.indexrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE NOT i.indisvalid;
