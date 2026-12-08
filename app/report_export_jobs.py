"""Background report exports (Performance & Scalability Guide s7).

User clicks Export -> POST /api/reports/export-jobs stores a
core_report_export_jobs row (status 'queued') and hands its id to this
module's small thread pool -> a worker claims the row (queued -> running,
SELECT ... FOR UPDATE SKIP LOCKED, so several uvicorn processes never run
one job twice), re-runs the report for its owner through
report_export.iter_report_batches (the same access gate / data scope / row
visibility / query / row formatter as the screen and the synchronous
/export/csv, but read from the DB EXPORT_BATCH_ROWS rows at a time with a
server-side cursor), writes each batch to a CSV or .xlsx (job.format) as
it arrives, stores the file (app/export_storage.py: local disk or an
S3-compatible bucket), marks the job done and notifies the owner (in-app
notification + websocket push). The owner downloads it with
GET /api/reports/export-jobs/{id}/download.

No new infrastructure: the job table is the queue. A sweeper thread (same
pattern as email_service's outbox) re-dispatches queued jobs whose
submitting process was lost, re-queues / fails 'running' jobs whose
heartbeat stopped (that process died), and deletes files past
RESULT_RETENTION.
"""

from __future__ import annotations

import datetime
import logging
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from . import crud, database, export_storage, models, report_export

logger = logging.getLogger(__name__)

EXPORT_BATCH_ROWS = 5000            # rows read from the DB / written to the file per batch
FORMATS = {                         # job.format -> (file extension, media type)
    "csv": ("csv", "text/csv; charset=utf-8"),
    "xlsx": ("xlsx", report_export.XLSX_MEDIA_TYPE),
}
MAX_WORKERS = 2                     # concurrent exports per backend process
MAX_ACTIVE_JOBS_PER_USER = 3        # queued + running, per user
MAX_ATTEMPTS = 2                    # a job whose worker died is retried once
HEARTBEAT_SECONDS = 30
STALE_AFTER = datetime.timedelta(minutes=3)       # no heartbeat for this long = worker died
QUEUED_LOST_AFTER = datetime.timedelta(seconds=60)
RESULT_RETENTION = datetime.timedelta(hours=24)
SWEEP_SECONDS = 60
EXPORT_SUBDIR = "_report_exports"   # under UPLOADS_DIR; never /media-servable (media_access -> 404)

_GENERIC_ERROR = "The export could not be generated. Please try again."

_executor = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="report-export")
_pending: set[tuple[str, uuid.UUID]] = set()
_pending_lock = threading.Lock()


class _JobError(Exception):
    """A user-facing reason the job failed."""


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _session(tenant_slug: str) -> Session:
    db = database.SessionLocal()
    database.set_session_tenant_slug(db, tenant_slug)
    return db


def absolute_path(rel_path: str) -> Path:
    """Local-disk location of an export key (the "local" storage backend)."""
    return export_storage.LocalExportStorage().absolute_path(rel_path)


# ── dispatch ────────────────────────────────────────────────────────────────

def submit(tenant_slug: str, job_id: uuid.UUID) -> None:
    """Queues the job on this process's pool (no-op if it's already waiting
    here). Call after the row's INSERT has committed."""
    key = (tenant_slug, job_id)
    with _pending_lock:
        if key in _pending:
            return
        _pending.add(key)
    _executor.submit(_run_pending, tenant_slug, job_id)


def _run_pending(tenant_slug: str, job_id: uuid.UUID) -> None:
    try:
        run_job(tenant_slug, job_id)
    except Exception:  # noqa: BLE001 - never kill the pool thread
        logger.exception("Report export %s failed unexpectedly", job_id)
    finally:
        with _pending_lock:
            _pending.discard((tenant_slug, job_id))


def _claim(tenant_slug: str, job_id: uuid.UUID) -> bool:
    """queued -> running, atomically across processes. False = another
    worker has it, or it's no longer queued."""
    J = models.ReportExportJob
    db = _session(tenant_slug)
    try:
        job = db.execute(
            select(J).where(J.id == job_id, J.status == "queued").with_for_update(skip_locked=True)
        ).scalar_one_or_none()
        if job is None:
            db.rollback()
            return False
        now = _now()
        job.status, job.started_at, job.heartbeat_at = "running", now, now
        job.attempts = (job.attempts or 0) + 1
        job.error = None
        db.commit()
        return True
    finally:
        db.close()


def _heartbeat_loop(tenant_slug: str, job_id: uuid.UUID, stop: threading.Event) -> None:
    J = models.ReportExportJob
    while not stop.wait(HEARTBEAT_SECONDS):
        db = _session(tenant_slug)
        try:
            db.execute(update(J).where(J.id == job_id, J.status == "running").values(heartbeat_at=_now()))
            db.commit()
        except Exception:  # noqa: BLE001 - a missed beat only risks a retry
            db.rollback()
            logger.warning("Report export %s: heartbeat failed", job_id, exc_info=True)
        finally:
            db.close()


def run_job(tenant_slug: str, job_id: uuid.UUID) -> str | None:
    """Claims and runs one job synchronously; returns its final status, or
    None when it couldn't be claimed. The pool calls this; tests may too."""
    if not _claim(tenant_slug, job_id):
        return None
    stop = threading.Event()
    beat = threading.Thread(target=_heartbeat_loop, args=(tenant_slug, job_id, stop),
                            name=f"report-export-hb-{job_id}", daemon=True)
    beat.start()
    try:
        return _execute(tenant_slug, job_id)
    finally:
        stop.set()


# ── the work ────────────────────────────────────────────────────────────────

def write_export(fmt: str, out, columns: list, batches, title: str = "Report") -> int:
    """Writes the export to the binary file [out] batch by batch and returns
    the row count. csv: the same bytes as POST /export/csv (BOM, CRLF,
    formula guard), flushed every EXPORT_BATCH_ROWS rows. xlsx: openpyxl's
    streaming writer, same columns and cell values."""
    from .routers.reports import iter_csv  # late: the router imports this module

    count = 0

    def rows():
        nonlocal count
        for batch in batches:
            count += len(batch)
            yield from batch

    if fmt == "xlsx":
        report_export.write_xlsx(out, columns, rows(), sheet_title=title)
    else:
        for chunk in iter_csv(columns, rows(), batch_rows=EXPORT_BATCH_ROWS):
            out.write(chunk)
    return count


def _write_file(tenant_slug: str, job_id: uuid.UUID, fmt: str, columns: list, batches,
                title: str) -> tuple[str, int, int]:
    """Writes the export to a staging file and hands it to the storage
    backend (local: renamed into <uploads>/_report_exports/<tenant>/, so a
    half-written file is never served; s3: uploaded). Returns (storage key,
    size, row count)."""
    ext, media_type = FORMATS[fmt]
    key = f"{EXPORT_SUBDIR}/{tenant_slug}/{job_id}.{ext}"
    store = export_storage.get_storage()
    staging = store.staging_path(key)
    try:
        with open(staging, "wb") as out:
            row_count = write_export(fmt, out, columns, batches, title)
        size = os.path.getsize(staging)
        store.commit(key, staging, media_type)
    except BaseException:
        store.discard(staging)
        raise
    return key, size, row_count


def _delete_file(rel_path: str | None) -> None:
    if not rel_path:
        return
    try:
        export_storage.get_storage().delete(rel_path)
    except Exception:  # noqa: BLE001 - best effort; the sweeper retries nothing else
        logger.warning("Report export: could not delete %s", rel_path, exc_info=True)


def _execute(tenant_slug: str, job_id: uuid.UUID) -> str:
    J = models.ReportExportJob
    database.set_tenant_context(tenant_slug)
    db = _session(tenant_slug)
    try:
        job = db.get(J, job_id)
        user = db.get(models.User, job.user_id)
        if user is None or user.status != "active":
            raise _JobError("Your account is no longer active.")
        database.set_session_current_user(db, user.id)
        # Re-checked at run time: access revoked since the click = no file.
        if not crud.report_access(db, user).allows(job.report_type):
            raise _JobError("You don't have access to this report.")
        req = job.request or {}
        drill = None
        if req.get("drill_down_column") and req.get("drill_down_value") is not None:
            drill = (req["drill_down_column"], req["drill_down_value"])
        report_type, title, company_id, user_id = job.report_type, job.title, job.company_id, user.id
        fmt = job.format if job.format in FORMATS else "csv"
        # Rows are read (server-side cursor) and written EXPORT_BATCH_ROWS
        # at a time inside this read transaction.
        columns, batches = report_export.iter_report_batches(
            db, user, report_type, req.get("params") or {}, drill, batch_rows=EXPORT_BATCH_ROWS)
        rel, size, row_count = _write_file(tenant_slug, job_id, fmt, columns, batches, title)
        db.rollback()  # end the long read transaction

        job = db.get(J, job_id, with_for_update=True)
        if job is None or job.status != "running":
            # The sweeper gave up on it meanwhile; don't resurrect it.
            _delete_file(rel)
            db.rollback()
            return job.status if job is not None else "failed"
        now = _now()
        job.status, job.finished_at, job.heartbeat_at = "done", now, now
        job.file_path, job.file_size, job.row_count = rel, size, row_count
        job.file_name = job.file_name or f"{job.id}.{FORMATS[fmt][0]}"
        job.expires_at = now + RESULT_RETENTION
        crud.create_notification(
            db, company_id, user_id, "Your export is ready",
            f'"{title}" ({row_count:,} row{"s" if row_count != 1 else ""}) is ready to download.',
            entity_type="report_export", entity_id=job_id,
        )
        db.commit()
        return "done"
    except _JobError as exc:
        db.rollback()
        message = str(exc)
    except HTTPException as exc:
        db.rollback()
        message = exc.detail if exc.status_code < 500 and isinstance(exc.detail, str) else _GENERIC_ERROR
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("Report export %s failed", job_id)
        message = _GENERIC_ERROR
    finally:
        db.close()
    _fail(tenant_slug, job_id, message)
    return "failed"


def _fail(tenant_slug: str, job_id: uuid.UUID, message: str, *, db: Session | None = None) -> None:
    """Marks the job failed and tells its owner. With [db], the caller
    commits; otherwise a session of its own."""
    own = db is None
    db = db or _session(tenant_slug)
    try:
        job = db.get(models.ReportExportJob, job_id)
        if job is None or job.status in ("done", "failed", "expired"):
            return
        job.status, job.error, job.finished_at = "failed", message[:1000], _now()
        crud.create_notification(
            db, job.company_id, job.user_id, "Export failed",
            f'"{job.title}" could not be exported: {message}',
            entity_type="report_export", entity_id=job.id,
        )
        if own:
            db.commit()
    except Exception:  # noqa: BLE001
        if own:
            db.rollback()
        logger.exception("Report export %s: could not record the failure", job_id)
    finally:
        if own:
            db.close()


# ── sweeper ─────────────────────────────────────────────────────────────────

def sweep(tenant_slug: str) -> dict:
    """One maintenance pass for a tenant; safe to run from every process
    at once (row locks with SKIP LOCKED)."""
    J = models.ReportExportJob
    now = _now()
    db = _session(tenant_slug)
    requeued = failed = expired = 0
    try:
        stale = db.scalars(
            select(J).where(J.status == "running", J.heartbeat_at < now - STALE_AFTER)
            .with_for_update(skip_locked=True).limit(50)
        ).all()
        for job in stale:
            if (job.attempts or 0) < MAX_ATTEMPTS:
                job.status, job.heartbeat_at = "queued", None
                requeued += 1
            else:
                _fail(tenant_slug, job.id, "The server stopped while preparing this export.", db=db)
                failed += 1
        old = db.scalars(
            select(J).where(J.status == "done", J.expires_at < now)
            .with_for_update(skip_locked=True).limit(100)
        ).all()
        for job in old:
            _delete_file(job.file_path)
            job.status, job.file_path = "expired", None
            expired += 1
        db.commit()
        lost = db.scalars(
            select(J.id).where(J.status == "queued", J.created_at < now - QUEUED_LOST_AFTER)
            .order_by(J.created_at).limit(20)
        ).all()
        db.commit()
    except ProgrammingError:
        db.rollback()
        logger.debug("Report export sweep skipped for %s (table missing?)", tenant_slug)
        return {}
    finally:
        db.close()
    for job_id in lost:
        submit(tenant_slug, job_id)
    if requeued or failed or expired or lost:
        logger.info("Report export sweep %s: %d re-dispatched, %d re-queued, %d failed, %d expired",
                    tenant_slug, len(lost), requeued, failed, expired)
    return {"dispatched": len(lost), "requeued": requeued, "failed": failed, "expired": expired}


_sweeper: threading.Thread | None = None
_sweeper_stop = threading.Event()


def _sweep_loop() -> None:
    from . import reminders  # tenant list (late import, as email_service does)

    delay = 5  # first pass right after startup: recovers what a restart left behind
    while not _sweeper_stop.wait(delay):
        delay = SWEEP_SECONDS
        try:
            slugs = reminders.active_tenant_slugs()
        except Exception:  # noqa: BLE001
            logger.exception("Report export sweep: could not list tenants")
            continue
        for slug in slugs:
            try:
                sweep(slug)
            except Exception:  # noqa: BLE001
                logger.exception("Report export sweep failed for %s", slug)


def start_sweeper() -> None:
    global _sweeper
    if _sweeper is not None and _sweeper.is_alive():
        return
    _sweeper_stop.clear()
    _sweeper = threading.Thread(target=_sweep_loop, name="report-export-sweeper", daemon=True)
    _sweeper.start()


def stop_sweeper() -> None:
    _sweeper_stop.set()
