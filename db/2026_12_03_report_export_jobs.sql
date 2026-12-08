-- Background report exports (Performance & Scalability Guide s7;
-- backend/app/report_export_jobs.py, models.ReportExportJob).
--
-- One row per "Export CSV" click: the request (report type + the screen's
-- query parameters) is stored, a worker thread claims the row
-- (queued -> running, SELECT ... FOR UPDATE SKIP LOCKED, so several backend
-- processes never run the same job twice), re-runs the report for the owner
-- with the same access checks as the screen, writes the CSV to disk in
-- 5,000-row batches and marks it done (or failed), then notifies the owner.
--   status        queued | running | done | failed | expired
--   heartbeat_at  refreshed while running; a 'running' row whose heartbeat
--                 stopped (the process died) is re-queued / failed by the
--                 sweeper.
--   file_path     relative to UPLOADS_DIR; NOT under a /media-servable
--                 entity folder -- the file is only served by
--                 GET /api/reports/export-jobs/{id}/download (owner only).
-- Additive and idempotent; _template + every tenant schema.

CREATE OR REPLACE FUNCTION pg_temp.report_export_jobs_apply(s text) RETURNS void AS $f$
BEGIN
    EXECUTE format(
        'CREATE TABLE IF NOT EXISTS %1$I.core_report_export_jobs (
            id uuid PRIMARY KEY,
            company_id uuid NOT NULL,
            user_id uuid NOT NULL,
            report_type varchar(40) NOT NULL,
            title varchar(150) NOT NULL,
            format varchar(10) NOT NULL DEFAULT ''csv'',
            request jsonb NOT NULL DEFAULT ''{}''::jsonb,
            status varchar(12) NOT NULL DEFAULT ''queued'',
            file_name varchar(200),
            file_path text,
            file_size bigint,
            row_count integer,
            error text,
            attempts integer NOT NULL DEFAULT 0,
            created_at timestamptz NOT NULL DEFAULT now(),
            started_at timestamptz,
            heartbeat_at timestamptz,
            finished_at timestamptz,
            expires_at timestamptz
        )', s);
    -- The owner's recent jobs, and the sweeper's queued/running scan.
    EXECUTE format('CREATE INDEX IF NOT EXISTS ix_report_export_jobs_user '
                   'ON %1$I.core_report_export_jobs (user_id, created_at DESC)', s);
    EXECUTE format('CREATE INDEX IF NOT EXISTS ix_report_export_jobs_active '
                   'ON %1$I.core_report_export_jobs (status, created_at) '
                   'WHERE status IN (''queued'', ''running'', ''done'')', s);
END
$f$ LANGUAGE plpgsql;

-- Run with:  cd backend && venv/Scripts/python db/run_hrms_migration.py db/2026_12_03_report_export_jobs.sql
-- (the runner defines pg_temp.hrms_schemas(): _template + every HRMS tenant).
DO $$
DECLARE
    s text;
BEGIN
    FOR s IN SELECT * FROM pg_temp.hrms_schemas() LOOP
        IF to_regclass(format('%I.core_notifications', s)) IS NULL THEN
            CONTINUE;
        END IF;
        PERFORM pg_temp.report_export_jobs_apply(s);
    END LOOP;
END $$;
