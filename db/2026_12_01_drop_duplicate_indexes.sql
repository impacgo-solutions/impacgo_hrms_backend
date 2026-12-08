-- =============================================================================
-- PERF 2026-12-01 (Performance & Scalability Guide s3: "Don't index every
-- column. Extra indexes use storage and slow down writes.")
-- Drops EXACT duplicate indexes on HRMS tables: same table, same columns / expressions /
-- operator classes / predicate / uniqueness / method. One index of every
-- duplicate group is kept (the one backing a constraint if any, else the
-- oldest by OID). Indexes that back a PRIMARY KEY / UNIQUE / EXCLUDE
-- constraint are never dropped.
-- =============================================================================
-- NOT EXECUTED BY THE APP. Review first -- the first query only LISTS what
-- would be dropped. Then run with psql OUTSIDE a transaction:
--
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f 2026_12_01_drop_duplicate_indexes.sql
-- =============================================================================

-- Indexes considered identical when everything that affects behaviour matches.
CREATE TEMP VIEW dup_index_candidates AS
WITH idx AS (
  SELECT i.indexrelid,
         i.indrelid,
         n.nspname,
         ic.relname AS index_name,
         EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conindid = i.indexrelid) AS backs_constraint,
         -- signature: table + method + columns + opclasses + collations + expressions + predicate + uniqueness
         concat_ws('|', i.indrelid::text, am.amname, i.indkey::text, i.indclass::text, i.indcollation::text,
                   coalesce(pg_get_expr(i.indexprs, i.indrelid), ''), coalesce(pg_get_expr(i.indpred, i.indrelid), ''),
                   i.indisunique::text, i.indnullsnotdistinct::text) AS signature
  FROM pg_index i
  JOIN pg_class ic ON ic.oid = i.indexrelid
  JOIN pg_namespace n ON n.oid = ic.relnamespace
  JOIN pg_am am ON am.oid = ic.relam
  WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
    AND i.indisvalid
    -- HRMS-owned tables only (app/models.py); ERP modules' tables are left alone.
    AND (SELECT relname FROM pg_class WHERE oid = i.indrelid) IN (
      'core_approval_actions', 'core_approval_requests', 'core_approval_workflow_steps', 'core_approval_workflows', 'core_attachments', 'core_audit_logs', 'core_bands', 'core_branches', 'core_business_units', 'core_companies', 'core_company_menu_items', 'core_company_modules', 'core_company_settings', 'core_contacts', 'core_custom_module_assignments', 'core_custom_module_records', 'core_custom_modules', 'core_customers', 'core_department_hr_representatives', 'core_departments', 'core_designation_permissions', 'core_designations', 'core_email_logs', 'core_employee_access_grants', 'core_employee_permissions', 'core_employees', 'core_field_rules', 'core_hierarchy_role_bindings', 'core_integrations', 'core_notification_preferences', 'core_notifications', 'core_number_series', 'core_permissions', 'core_role_permissions', 'core_roles', 'core_sub_departments', 'core_user_roles', 'core_users', 'fin_fiscal_years', 'hcm_agreement_acceptances', 'hcm_agreement_templates', 'hcm_appointment_letter_templates', 'hcm_appointment_letters', 'hcm_appraisal_cycles', 'hcm_appraisals', 'hcm_asset_assignments', 'hcm_asset_images', 'hcm_asset_inventory', 'hcm_asset_recovery_deductions', 'hcm_asset_requests', 'hcm_attendance_records', 'hcm_attendance_regularizations', 'hcm_attendance_sessions', 'hcm_benefit_categories', 'hcm_benefit_category_assignments', 'hcm_benefit_category_items', 'hcm_break_records', 'hcm_candidate_portal_links', 'hcm_candidates', 'hcm_celebration_log', 'hcm_certifications', 'hcm_company_okrs', 'hcm_compliance_exceptions', 'hcm_compliance_runs', 'hcm_compliance_settings', 'hcm_custom_field_values', 'hcm_custom_fields', 'hcm_document_records', 'hcm_email_templates', 'hcm_employee_advances', 'hcm_employee_benefits', 'hcm_employee_document_meta', 'hcm_employee_education', 'hcm_employee_experience_summary', 'hcm_employee_lifecycle_events', 'hcm_employee_prior_experience', 'hcm_employee_rate_history', 'hcm_employee_skill_ratings', 'hcm_employee_skills', 'hcm_exit_checklist_items', 'hcm_exit_letter_html_templates', 'hcm_exit_letters', 'hcm_exit_requests', 'hcm_expense_claim_advances', 'hcm_expense_claim_lines', 'hcm_expense_claim_taxes', 'hcm_expense_claim_types', 'hcm_expense_claims', 'hcm_final_settlement_lines', 'hcm_final_settlements', 'hcm_finance_link_settings', 'hcm_finance_outbox', 'hcm_form_field_options', 'hcm_form_field_settings', 'hcm_freelancer_defaults', 'hcm_goals', 'hcm_hiring_requisitions', 'hcm_holiday_imports', 'hcm_holidays', 'hcm_intern_offer_letter_html_templates', 'hcm_interview_feedback', 'hcm_interview_participants', 'hcm_interview_round_interviewers', 'hcm_interview_rounds', 'hcm_interviews', 'hcm_job_applications', 'hcm_job_openings', 'hcm_learning_document_history', 'hcm_learning_documents', 'hcm_learning_folders', 'hcm_leave_allocations', 'hcm_leave_requests', 'hcm_leave_types', 'hcm_leave_withdrawals', 'hcm_loan_recoveries', 'hcm_loans', 'hcm_offer_letter_html_templates', 'hcm_offers', 'hcm_overtime_compensations', 'hcm_overtime_requests', 'hcm_overtime_settings', 'hcm_payroll_arrears', 'hcm_payroll_reimbursement_components', 'hcm_payroll_reimbursement_inclusions', 'hcm_payroll_runs', 'hcm_payslip_html_templates', 'hcm_policy_documents', 'hcm_preboarding_documents', 'hcm_preboarding_tasks', 'hcm_preboardings', 'hcm_recognitions', 'hcm_recruitment_history', 'hcm_recruitment_settings', 'hcm_salary_components', 'hcm_salary_revision_requests', 'hcm_salary_slip_lines', 'hcm_salary_slip_reimbursement_lines', 'hcm_salary_slips', 'hcm_salary_structure_assignment_overrides', 'hcm_salary_structure_assignments', 'hcm_salary_structure_lines', 'hcm_salary_structures', 'hcm_shift_assignments', 'hcm_shift_reminders', 'hcm_shifts', 'hcm_tax_declarations', 'hcm_training_courses', 'hcm_training_enrollments', 'hcm_training_sessions', 'hcm_travel_costing', 'hcm_travel_itinerary', 'hcm_travel_requests', 'hcm_variable_pay_payouts', 'pm_milestones', 'pm_project_budgets', 'pm_project_categories', 'pm_project_phases', 'pm_project_roles', 'pm_project_status_history', 'pm_projects', 'pm_resource_allocations', 'pm_task_assignments', 'pm_task_history', 'pm_task_submissions', 'pm_tasks', 'pm_time_entries', 'pm_timesheets'
    )
),
ranked AS (
  SELECT idx.*,
         row_number() OVER (PARTITION BY signature ORDER BY backs_constraint DESC, indexrelid) AS rn
  FROM idx
)
SELECT nspname, index_name, indrelid::regclass AS table_name, signature
FROM ranked
WHERE rn > 1 AND NOT backs_constraint;

-- 1. Review: what will be dropped.
SELECT nspname, table_name, index_name FROM dup_index_candidates ORDER BY 1, 2, 3;

-- 2. Drop them (each statement on its own, outside a transaction).
SELECT format('DROP INDEX CONCURRENTLY IF EXISTS %I.%I', nspname, index_name)
FROM dup_index_candidates
ORDER BY nspname, index_name
\gexec
