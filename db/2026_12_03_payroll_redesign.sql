-- Payroll UX redesign (pay-run workspace): salary holds and statutory
-- filing status. Additive and idempotent; _template + every HRMS tenant.
--
--   hcm_payroll_salary_holds       one row per hold of one payslip's salary.
--                                  A hold is active while released_at IS NULL
--                                  (at most one active hold per slip). Held
--                                  net pay is left out of the bank file.
--                                  source: manual | auto_bank (no bank account
--                                  when the run was locked). ON DELETE CASCADE
--                                  on slip_id: regenerating a run deletes a
--                                  slip whose employee is no longer payable.
--   hcm_payroll_statutory_filings  per run and statutory kind (tds | pf | esi |
--                                  pt): marked filed / paid, with reference.
--
-- Run activity (generated / submitted / sent back / approved / locked / paid /
-- held / released / filed) is read from core_audit_logs (doctype
-- 'payroll_run'), which the lifecycle already writes -- no new table.
--
-- Run with:  cd backend && venv/Scripts/python db/run_hrms_migration.py db/2026_12_03_payroll_redesign.sql [--dry-run]

DO $$
DECLARE
    s text;
BEGIN
    FOR s IN SELECT * FROM pg_temp.hrms_schemas() LOOP
        IF to_regclass(format('%I.hcm_payroll_runs', s)) IS NULL
           OR to_regclass(format('%I.hcm_salary_slips', s)) IS NULL
           OR to_regclass(format('%I.core_employees', s)) IS NULL THEN
            CONTINUE;
        END IF;

        EXECUTE format($q$CREATE TABLE IF NOT EXISTS %1$I.hcm_payroll_salary_holds (
            id uuid PRIMARY KEY,
            company_id uuid NOT NULL,
            payroll_run_id uuid NOT NULL REFERENCES %1$I.hcm_payroll_runs(id),
            slip_id uuid NOT NULL REFERENCES %1$I.hcm_salary_slips(id) ON DELETE CASCADE,
            employee_id uuid NOT NULL REFERENCES %1$I.core_employees(id),
            reason varchar(300) NOT NULL,
            source varchar(12) NOT NULL DEFAULT 'manual',
            held_by uuid,
            held_at timestamptz NOT NULL DEFAULT now(),
            released_by uuid,
            released_at timestamptz,
            release_note varchar(300))$q$, s);
        EXECUTE format('CREATE INDEX IF NOT EXISTS ix_payroll_salary_holds_run '
                       'ON %I.hcm_payroll_salary_holds (payroll_run_id)', s);
        EXECUTE format('CREATE UNIQUE INDEX IF NOT EXISTS uq_payroll_salary_holds_active_slip '
                       'ON %I.hcm_payroll_salary_holds (slip_id) WHERE released_at IS NULL', s);

        EXECUTE format($q$CREATE TABLE IF NOT EXISTS %1$I.hcm_payroll_statutory_filings (
            id uuid PRIMARY KEY,
            company_id uuid NOT NULL,
            payroll_run_id uuid NOT NULL REFERENCES %1$I.hcm_payroll_runs(id),
            kind varchar(10) NOT NULL,
            amount numeric(14,2) NOT NULL DEFAULT 0,
            reference varchar(100),
            filed_on date,
            filed_by uuid,
            filed_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT ck_payroll_statutory_filings_kind CHECK (kind IN ('tds', 'pf', 'esi', 'pt')),
            CONSTRAINT uq_payroll_statutory_filings_run_kind UNIQUE (payroll_run_id, kind))$q$, s);
    END LOOP;
END
$$;
