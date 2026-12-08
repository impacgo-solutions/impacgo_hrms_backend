-- How a Loss of Pay day is priced: 'calendar' (monthly pay / days in the month), 'fixed30' (/ 30) or
-- 'working' (/ working days). Default calendar. Idempotent.
-- Run: venv/Scripts/python db/run_hrms_migration.py db/2026_12_08_lop_day_basis.sql
DO $$ DECLARE s text; BEGIN
  FOR s IN SELECT * FROM pg_temp.hrms_schemas() LOOP
    IF to_regclass(format('%I.core_company_settings', s)) IS NULL THEN CONTINUE; END IF;
    EXECUTE format($q$ALTER TABLE %I.core_company_settings
        ADD COLUMN IF NOT EXISTS lop_day_basis varchar(12) NOT NULL DEFAULT 'calendar'$q$, s);
  END LOOP;
END $$;
