-- Freelancer fixed monthly stipend (optional; OFF by default = no stipend).
-- core_employees.freelancer_stipend_enabled / freelancer_stipend_monthly. The amount is in the freelancer's
-- rate currency (contract_rate_currency, else the company currency). Additive and idempotent; _template plus
-- every HRMS tenant schema.
--
--     cd backend && venv/Scripts/python db/run_hrms_migration.py db/2026_12_09_freelancer_stipend.sql

DO $$
DECLARE
    s text;
BEGIN
    FOR s IN SELECT * FROM pg_temp.hrms_schemas() LOOP
        IF to_regclass(format('%I.core_employees', s)) IS NULL THEN
            CONTINUE;
        END IF;
        EXECUTE format('ALTER TABLE %I.core_employees
            ADD COLUMN IF NOT EXISTS freelancer_stipend_enabled boolean NOT NULL DEFAULT false,
            ADD COLUMN IF NOT EXISTS freelancer_stipend_monthly numeric(12,2)', s);
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_employee_stipend_amount'
                       AND conrelid = format('%I.core_employees', s)::regclass) THEN
            EXECUTE format('ALTER TABLE %I.core_employees ADD CONSTRAINT ck_employee_stipend_amount
                CHECK (NOT freelancer_stipend_enabled OR freelancer_stipend_monthly > 0)', s);
        END IF;
        RAISE NOTICE 'freelancer stipend columns ready for %', s;
    END LOOP;
END $$;
