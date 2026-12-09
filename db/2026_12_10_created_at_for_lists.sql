-- Newest-first default sort: record lists order by created_at DESC (see crud.created_sort_key). These tables had no created_at,
-- so a new row could not be placed first. ADDITIVE and idempotent: a nullable timestamptz plus DEFAULT now() for rows added from
-- now on (the app also stamps it, see database._stamp_audit_fields). Existing rows keep NULL = "created before this change":
-- they sort after every new row and keep their previous order among themselves, so nothing visible moves for old data.
-- No data is changed. _template plus every HRMS tenant schema.
--
--     cd backend && venv/Scripts/python db/run_hrms_migration.py db/2026_12_10_created_at_for_lists.sql

DO $$
DECLARE
    s text;
    t text;
BEGIN
    FOR s IN SELECT * FROM pg_temp.hrms_schemas() LOOP
        FOREACH t IN ARRAY ARRAY['hcm_asset_inventory', 'hcm_asset_requests', 'hcm_loans', 'hcm_tax_declarations',
                                 'hcm_salary_revision_requests', 'hcm_company_okrs', 'hcm_employee_skill_ratings',
                                 'hcm_asset_assignments', 'hcm_document_records', 'hcm_attendance_regularizations'] LOOP
            IF to_regclass(format('%I.%I', s, t)) IS NULL THEN
                CONTINUE;
            END IF;
            EXECUTE format('ALTER TABLE %I.%I ADD COLUMN IF NOT EXISTS created_at timestamptz', s, t);
            EXECUTE format('ALTER TABLE %I.%I ALTER COLUMN created_at SET DEFAULT now()', s, t);
        END LOOP;
        RAISE NOTICE 'created_at ready for %', s;
    END LOOP;
END $$;
