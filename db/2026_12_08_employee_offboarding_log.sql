-- Freelancer deactivation / re-activation history. Append-only (the app never updates or deletes rows).
-- Idempotent. Run: venv/Scripts/python db/run_hrms_migration.py db/2026_12_08_employee_offboarding_log.sql
DO $$ DECLARE s text; BEGIN
  FOR s IN SELECT * FROM pg_temp.hrms_schemas() LOOP
    IF to_regclass(format('%I.core_employees', s)) IS NULL THEN CONTINUE; END IF;
    EXECUTE format($q$CREATE TABLE IF NOT EXISTS %I.hcm_employee_offboarding_log (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        company_id uuid NOT NULL,
        employee_id uuid NOT NULL,
        action varchar(12) NOT NULL,
        reason varchar(30),
        note text,
        effective_date date,
        status_before varchar(30),
        status_after varchar(30),
        open_items jsonb,
        performed_by uuid,
        performed_at timestamptz NOT NULL DEFAULT now()
      )$q$, s);
    EXECUTE format('CREATE INDEX IF NOT EXISTS ix_hcm_emp_offboarding_employee ON %I.hcm_employee_offboarding_log (employee_id, performed_at DESC)', s);
    EXECUTE format('CREATE INDEX IF NOT EXISTS ix_hcm_emp_offboarding_company ON %I.hcm_employee_offboarding_log (company_id, action, performed_at DESC)', s);
  END LOOP;
END $$;
