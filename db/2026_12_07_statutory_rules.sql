-- Statutory rules + company statutory profile. Idempotent, additive only.
-- Run: venv/Scripts/python db/run_hrms_migration.py db/2026_12_07_statutory_rules.sql [--dry-run]
--
--  * hcm_statutory_rule: dated company overrides of the built-in statutory
--    defaults (PF / ESI rates and ceilings, Professional Tax slabs).
--  * core_company_settings: which schemes the company runs (PF, ESI, PT), the
--    Professional Tax state and the optional second approval stage.
--  * pf_wage_ceiling becomes nullable: NULL = "use the government figure in
--    force"; the old default 15000 is cleared so it stops overriding the
--    ceiling the Government raised to 25,000 on 17 Sep 2026.

DO $$ DECLARE s text; BEGIN
  FOR s IN SELECT * FROM pg_temp.hrms_schemas() LOOP
    IF to_regclass(format('%I.core_company_settings', s)) IS NULL THEN CONTINUE; END IF;

    EXECUTE format($q$CREATE TABLE IF NOT EXISTS %I.hcm_statutory_rule (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        company_id uuid NOT NULL,
        code varchar(40) NOT NULL,
        state varchar(80),
        value numeric(14,4),
        slabs jsonb,
        effective_from date NOT NULL,
        note varchar(300),
        created_by uuid,
        created_at timestamptz NOT NULL DEFAULT now()
      )$q$, s);
    EXECUTE format('CREATE INDEX IF NOT EXISTS ix_hcm_statutory_rule_company_code ON %I.hcm_statutory_rule (company_id, code)', s);

    EXECUTE format($q$ALTER TABLE %I.core_company_settings
        ADD COLUMN IF NOT EXISTS pf_enabled boolean NOT NULL DEFAULT true,
        ADD COLUMN IF NOT EXISTS esi_enabled boolean NOT NULL DEFAULT true,
        ADD COLUMN IF NOT EXISTS pt_enabled boolean NOT NULL DEFAULT false,
        ADD COLUMN IF NOT EXISTS pt_state varchar(80),
        ADD COLUMN IF NOT EXISTS pf_on_actual_basic boolean NOT NULL DEFAULT false,
        ADD COLUMN IF NOT EXISTS payroll_review_required boolean NOT NULL DEFAULT false$q$, s);
    EXECUTE format('ALTER TABLE %I.core_company_settings ALTER COLUMN pf_wage_ceiling DROP NOT NULL', s);
    EXECUTE format('ALTER TABLE %I.core_company_settings ALTER COLUMN pf_wage_ceiling DROP DEFAULT', s);
    EXECUTE format('UPDATE %I.core_company_settings SET pf_wage_ceiling = NULL WHERE pf_wage_ceiling = 15000', s);
  END LOOP;
END $$;
