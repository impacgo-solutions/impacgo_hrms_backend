-- Soft delete for HRMS master data, draft records and (phase 2) business records (idempotent; safe to run twice).
--
--   cd backend
--   python db/run_hrms_migration.py db/2026_11_30_soft_delete.sql [--dry-run]
--
-- The application code (app/soft_delete.py, models.SoftDeleteMixin) works only
-- AFTER this migration has been applied: every ORM SELECT on those models names
-- deleted_at.
--
-- For every HRMS tenant schema (public.tenants joined to an enabled 'hcm' row of
-- public.tenant_modules; missing schemas / tables are skipped):
--   1. ADD COLUMN IF NOT EXISTS deleted_at timestamptz, deleted_by uuid, delete_reason text
--      (hcm_job_openings / hcm_candidates / hcm_job_applications already have
--      deleted_at: only the other two are added);
--   2. partial index on (deleted_at) WHERE deleted_at IS NOT NULL;
--   3. every non-primary UNIQUE index / unique constraint on an in-scope table
--      becomes a PARTIAL unique index "... AND deleted_at IS NULL", so a code or
--      name can be reused after its holder is deleted.
-- The shared _template schema is NOT touched. New tenants get the same columns,
-- indexes and partial uniques from provision_tenant (soft_delete.apply_to_schema).
-- Never touches public.users or any non-HRMS schema.
DO $$
DECLARE
    s text;
    t text;
    r record;
    n_cols int := 0;
    n_idx int := 0;
    -- in-scope tables: all get the three columns + partial uniques
    full_tables text[] := ARRAY[
        'core_branches', 'core_business_units', 'core_departments', 'core_sub_departments',
        'core_bands', 'core_roles', 'core_custom_modules',
        'hcm_shifts', 'hcm_holidays', 'hcm_leave_types',
        'hcm_benefit_categories', 'hcm_benefit_category_items', 'hcm_expense_claim_types',
        'hcm_salary_structures', 'hcm_asset_inventory', 'hcm_policy_documents',
        'hcm_payslip_html_templates', 'hcm_offer_letter_html_templates',
        'hcm_intern_offer_letter_html_templates', 'hcm_exit_letter_html_templates',
        'hcm_email_templates', 'hcm_agreement_templates', 'hcm_appointment_letter_templates',
        'hcm_custom_fields', 'hcm_travel_requests', 'hcm_expense_claims',
        -- phase 2: business records that used to be hard deleted
        'hcm_document_records', 'hcm_salary_structure_assignments', 'hcm_salary_structure_assignment_overrides',
        'pm_resource_allocations', 'pm_time_entries', 'core_custom_module_records', 'core_attachments',
        -- phase 4 (sweep): timesheets, admin-added dropdown options, asset images / documents
        'pm_timesheets', 'hcm_form_field_options', 'hcm_asset_images',
        'pm_wt_activities'];  -- WorkTrack activity feed (raw SQL, filtered in worktrack._activity_rows)
    -- learning documents / folders keep is_deleted / deleted_at / deleted_by_user_id; only delete_reason is added
    learning_tables text[] := ARRAY['hcm_learning_documents', 'hcm_learning_folders'];
    -- tables that already had deleted_at
    extra_tables text[] := ARRAY['hcm_job_openings', 'hcm_candidates', 'hcm_job_applications'];
BEGIN
    FOR s IN
        SELECT DISTINCT t2.slug
          FROM public.tenants t2
          JOIN public.tenant_modules tm
            ON tm.tenant_slug = t2.slug AND tm.module_code = 'hcm' AND tm.is_enabled
          JOIN information_schema.schemata sc ON sc.schema_name = t2.slug
    LOOP
        FOREACH t IN ARRAY learning_tables LOOP
            IF to_regclass(format('%I.%I', s, t)) IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM information_schema.columns
                     WHERE table_schema = s AND table_name = t AND column_name = 'delete_reason') THEN
                EXECUTE format('ALTER TABLE %I.%I ADD COLUMN IF NOT EXISTS delete_reason text NULL', s, t);
            END IF;
        END LOOP;
        FOREACH t IN ARRAY full_tables || extra_tables LOOP
            IF to_regclass(format('%I.%I', s, t)) IS NULL THEN
                CONTINUE;
            END IF;
            -- Only take the ALTER / CREATE INDEX lock when something is actually missing, so a re-run
            -- never waits behind (or blocks) live sessions.
            IF t <> ALL (extra_tables) AND NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_schema = s AND table_name = t AND column_name = 'deleted_at') THEN
                EXECUTE format('ALTER TABLE %I.%I ADD COLUMN IF NOT EXISTS deleted_at timestamptz NULL', s, t);
            END IF;
            IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_schema = s AND table_name = t AND column_name = 'deleted_by') THEN
                EXECUTE format('ALTER TABLE %I.%I ADD COLUMN IF NOT EXISTS deleted_by uuid NULL', s, t);
            END IF;
            IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_schema = s AND table_name = t AND column_name = 'delete_reason') THEN
                EXECUTE format('ALTER TABLE %I.%I ADD COLUMN IF NOT EXISTS delete_reason text NULL', s, t);
            END IF;
            IF to_regclass(format('%I.%I', s, 'ix_' || t || '_deleted_at')) IS NULL THEN
                EXECUTE format(
                    'CREATE INDEX IF NOT EXISTS %I ON %I.%I (deleted_at) WHERE deleted_at IS NOT NULL',
                    'ix_' || t || '_deleted_at', s, t);
            END IF;
            n_cols := n_cols + 1;

            IF t = ANY (extra_tables) THEN
                CONTINUE;  -- openings / candidates / applications keep their indexes
            END IF;

            -- unique constraints (not referenced by a foreign key) -> partial unique index
            FOR r IN
                SELECT k.conname, k.conindid, pg_get_constraintdef(k.oid) AS def
                  FROM pg_constraint k
                 WHERE k.conrelid = to_regclass(format('%I.%I', s, t)) AND k.contype = 'u'
                   AND NOT EXISTS (SELECT 1 FROM pg_constraint f WHERE f.contype = 'f' AND f.conindid = k.conindid)
            LOOP
                -- def looks like: UNIQUE (company_id, code)
                EXECUTE format('ALTER TABLE %I.%I DROP CONSTRAINT %I', s, t, r.conname);
                EXECUTE format('CREATE UNIQUE INDEX %I ON %I.%I %s WHERE deleted_at IS NULL',
                               r.conname, s, t, regexp_replace(r.def, '^UNIQUE (NULLS NOT DISTINCT )?', ''));
                n_idx := n_idx + 1;
            END LOOP;

            -- plain unique indexes -> same predicate AND deleted_at IS NULL
            FOR r IN
                SELECT ix.indexname, ix.indexdef
                  FROM pg_indexes ix
                  JOIN pg_class c ON c.relname = ix.indexname
                                 AND c.relnamespace = (SELECT oid FROM pg_namespace WHERE nspname = s)
                  JOIN pg_index i ON i.indexrelid = c.oid
                 WHERE ix.schemaname = s AND ix.tablename = t
                   AND i.indisunique AND NOT i.indisprimary
                   AND ix.indexdef NOT ILIKE '%deleted_at%'
                   AND NOT EXISTS (SELECT 1 FROM pg_constraint k WHERE k.conindid = c.oid)
            LOOP
                EXECUTE format('DROP INDEX %I.%I', s, r.indexname);
                IF position(' WHERE ' IN r.indexdef) > 0 THEN
                    EXECUTE r.indexdef || ' AND (deleted_at IS NULL)';
                ELSE
                    EXECUTE r.indexdef || ' WHERE (deleted_at IS NULL)';
                END IF;
                n_idx := n_idx + 1;
            END LOOP;
        END LOOP;
        RAISE NOTICE '%: soft-delete columns ensured', s;
    END LOOP;
    RAISE NOTICE 'soft delete: % table(s) processed, % unique index(es) made partial', n_cols, n_idx;
END
$$;
