-- 021_soft_delete_users.sql  --  Phase 3 stage 1: shared soft delete for USERS across the ERP.
--
-- WRITTEN, NOT YET APPLIED. Idempotent: every step checks the catalog first and only ALTER / CREATE when something is missing,
-- so a second run changes nothing and takes no table lock beyond a catalog lookup.
--
-- What it does, per target table:
--   public.users            (shared login / routing table, all apps)
--   public.admin_users      (HRMS global login table; skipped when it does not exist)
--   <tenant>.core_users     (every schema named in public.tenants whose core_users exists; others are skipped)
--   _template.core_users    (the schema new tenants are cloned from, if present, so tenants created later get the columns)
--   1. adds deleted_at timestamptz, deleted_by uuid, delete_reason text, purge_after timestamptz  (one ALTER, only the missing ones)
--   2. partial index  ix_<table>_purge_after (purge_after) WHERE deleted_at IS NOT NULL   (list-deleted + purge job)
--   3. trigger trg_<table>_purge_after: purge_after := deleted_at + 3 years when deleted_at is set and purge_after is NULL,
--      and purge_after := NULL when deleted_at is NULL (a restore).  timestamptz + interval is not IMMUTABLE, so a generated
--      column is not possible; the trigger keeps the rule in one place even if an app forgets it.
--   4. email uniqueness becomes "among live users": creates ux_<table>_email_live ON (lower(email)) WHERE deleted_at IS NULL,
--      then drops the legacy NON-partial single-column unique constraint/index on email or lower(email).
--
-- Legacy names found in the repo (the script does NOT depend on them, it discovers uniques by definition):
--   public.users             users_email_unique (constraint, HRMS full_db.sql) ; tests use users_email_key (inline UNIQUE)
--   public.admin_users       admin_users_email_unique (constraint)
--   <tenant>.core_users      ux_users_email  (unique index on lower(email))  -- HRMS db01 fix, Portal fixture
--                            users_email_key (unique index on email)         -- Finance tenant_delta 03/05
--   There is no username column on any of these tables.
--
-- Not touched: public.portal_identities / portal_user_access / portal_user_roles (they keep their rows until purge so a restore
-- can re-link and re-enable the same Keycloak account), core_employees (employees are not deleted by this phase).
--
-- Locking: SET LOCAL lock_timeout 3s.  Each target runs in its own PL/pgSQL BEGIN..EXCEPTION block (= a savepoint). A target that
-- cannot get its lock in 3s (or fails for any other reason) is rolled back ALONE, a WARNING is raised with its name, and the run
-- goes on; the final NOTICE lists the failed targets. Just run the file again later - it picks up only what is left.
-- The unique-index step is its own sub-block: if the new partial index cannot be built (e.g. two live rows whose emails differ only
-- by case) the old unique is KEPT and a WARNING says so; the columns/index/trigger of that table stay.
-- The user tables are small, so the CREATE UNIQUE INDEX (SHARE lock) is brief. Locks are released at COMMIT at the end of the file.
-- NOTE: plain CREATE INDEX (not CONCURRENTLY) because CONCURRENTLY cannot run inside this transaction / loop.
--
-- Run:  psql -v ON_ERROR_STOP=1 -f 021_soft_delete_users.sql   (as the table owner / a superuser)

BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '60s';

-- shared trigger function (catalog-only change)
CREATE OR REPLACE FUNCTION public.users_soft_delete_stamp() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  IF NEW.deleted_at IS NULL THEN
    NEW.purge_after := NULL;
  ELSIF NEW.purge_after IS NULL THEN
    NEW.purge_after := NEW.deleted_at + interval '3 years';
  END IF;
  RETURN NEW;
END
$fn$;

DO $mig$
DECLARE
  t        record;
  ix       record;
  qname    text;
  rel      oid;
  adds     text[];
  col      text;
  typ      text;
  nm       text;
  emailatt int2;
  failed   text[] := '{}';
  ok       int := 0;
  skipped  int := 0;
BEGIN
  FOR t IN
    SELECT 'public'::text AS sch, 'users'::text AS tbl
    UNION ALL SELECT 'public', 'admin_users'
    UNION ALL SELECT '_template', 'core_users'
    UNION ALL SELECT x.slug::text, 'core_users' FROM public.tenants x WHERE x.slug IS NOT NULL
  LOOP
    qname := format('%I.%I', t.sch, t.tbl);
    rel := to_regclass(qname);
    IF rel IS NULL THEN
      skipped := skipped + 1;
      RAISE NOTICE 'skip %: table does not exist', qname;
      CONTINUE;
    END IF;

    BEGIN  -- savepoint for this target
      -- 1. columns (one ALTER, only when something is missing)
      adds := '{}';
      FOR col, typ IN SELECT v.c, v.t FROM (VALUES ('deleted_at', 'timestamptz'), ('deleted_by', 'uuid'),
                                                   ('delete_reason', 'text'), ('purge_after', 'timestamptz')) AS v(c, t)
      LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = rel AND attname = col AND NOT attisdropped) THEN
          adds := adds || format('ADD COLUMN %I %s', col, typ);
        END IF;
      END LOOP;
      IF array_length(adds, 1) > 0 THEN
        EXECUTE format('ALTER TABLE %s %s', qname, array_to_string(adds, ', '));
      END IF;

      -- 2. partial index for the purge job / list-deleted
      nm := 'ix_' || t.tbl || '_purge_after';
      IF to_regclass(format('%I.%I', t.sch, nm)) IS NULL THEN
        EXECUTE format('CREATE INDEX %I ON %s (purge_after) WHERE deleted_at IS NOT NULL', nm, qname);
      END IF;

      -- 3. purge_after trigger
      nm := 'trg_' || t.tbl || '_purge_after';
      IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = rel AND tgname = nm AND NOT tgisinternal) THEN
        EXECUTE format('CREATE TRIGGER %I BEFORE INSERT OR UPDATE OF deleted_at, purge_after ON %s '
                       'FOR EACH ROW EXECUTE FUNCTION public.users_soft_delete_stamp()', nm, qname);
      END IF;

      -- 4. email unique among live rows
      BEGIN  -- nested savepoint: a failure here keeps steps 1-3
        nm := 'ux_' || t.tbl || '_email_live';
        IF to_regclass(format('%I.%I', t.sch, nm)) IS NULL THEN
          EXECUTE format('CREATE UNIQUE INDEX %I ON %s (lower(email::text)) WHERE deleted_at IS NULL', nm, qname);
        END IF;
        SELECT attnum INTO emailatt FROM pg_attribute WHERE attrelid = rel AND attname = 'email' AND NOT attisdropped;
        FOR ix IN
          SELECT i.indexrelid, ic.relname AS idxname, c.conname
            FROM pg_index i
            JOIN pg_class ic ON ic.oid = i.indexrelid
            LEFT JOIN pg_constraint c ON c.conindid = i.indexrelid AND c.conrelid = i.indrelid AND c.contype = 'u'
           WHERE i.indrelid = rel AND i.indisunique AND NOT i.indisprimary AND i.indpred IS NULL
             AND ic.relname <> nm
             AND i.indnatts = 1
             AND ( i.indkey[0] = emailatt
                   OR (i.indkey[0] = 0 AND pg_get_expr(i.indexprs, i.indrelid) IN ('lower((email)::text)', 'lower(email)')) )
        LOOP
          IF ix.conname IS NOT NULL THEN
            EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', qname, ix.conname);
            RAISE NOTICE '%: dropped legacy unique constraint %', qname, ix.conname;
          ELSE
            EXECUTE format('DROP INDEX %I.%I', t.sch, ix.idxname);
            RAISE NOTICE '%: dropped legacy unique index %', qname, ix.idxname;
          END IF;
        END LOOP;
      EXCEPTION WHEN OTHERS THEN
        RAISE WARNING '%: email-unique conversion NOT done (%: %); old unique left as it was, run again after fixing', qname, SQLSTATE, SQLERRM;
        failed := failed || (qname || ' [unique]');
      END;

      ok := ok + 1;
    EXCEPTION WHEN OTHERS THEN
      RAISE WARNING '%: rolled back (%: %); run again later', qname, SQLSTATE, SQLERRM;
      failed := failed || qname;
    END;
  END LOOP;

  RAISE NOTICE '021_soft_delete_users: % targets processed, % skipped (missing table), % problems%',
               ok, skipped, coalesce(array_length(failed, 1), 0),
               CASE WHEN array_length(failed, 1) > 0 THEN ': ' || array_to_string(failed, ', ') ELSE '' END;
END
$mig$;

COMMIT;

-- Verification (read-only), after applying:
--   select table_schema, table_name from information_schema.columns where column_name = 'purge_after' order by 1, 2;
--   select schemaname, tablename, indexname, indexdef from pg_indexes
--    where indexname in ('ux_users_email_live', 'ux_admin_users_email_live', 'ux_core_users_email_live') order by 1, 2;
--   -- legacy uniques that should be gone (expect 0 rows):
--   select schemaname, tablename, indexname from pg_indexes
--    where indexdef ilike 'create unique%' and indexdef !~* 'where' and indexdef ~* '\((lower\(\(?email\)?(::text)?\)\)?|email)\)$'
--      and tablename in ('users', 'admin_users', 'core_users');
