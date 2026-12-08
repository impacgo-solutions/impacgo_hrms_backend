-- Salary components can be switched off (inactive) instead of deleted once used. Idempotent.
-- Run: venv/Scripts/python db/run_hrms_migration.py db/2026_12_07_salary_component_active.sql
DO $$ DECLARE s text; BEGIN
  FOR s IN SELECT * FROM pg_temp.hrms_schemas() LOOP
    IF to_regclass(format('%I.hcm_salary_components', s)) IS NULL THEN CONTINUE; END IF;
    EXECUTE format('ALTER TABLE %I.hcm_salary_components ADD COLUMN IF NOT EXISTS is_active boolean NOT NULL DEFAULT true', s);
  END LOOP;
END $$;
