"""Background report exports (app/report_export_jobs.py,
POST/GET /api/reports/export-jobs[/{id}[/download]]).

    cd backend && venv/Scripts/python -m unittest tests.test_report_export_jobs -v

Live DB, tenant acme (PEOPLE_TEST_TENANT overrides). The worker runs in its
own committed sessions, so unlike the rollback-only suites this one COMMITS
its job rows and deletes them (plus their notifications and files) in
cleanup. Needs db/2026_12_03_report_export_jobs.sql applied.
"""

from __future__ import annotations

import datetime
import io
import math
import os
import sys
import unittest
import uuid
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import delete, event, select  # noqa: E402

from app import crud, database, deps, export_storage, main, models, report_export  # noqa: E402
from app import report_export_jobs as jobs  # noqa: E402
from app.routers import reports as reports_router  # noqa: E402
from app.storage import winlong_path  # noqa: E402

TENANT = os.environ.get("PEOPLE_TEST_TENANT", "acme")
TODAY = datetime.date.today()
PAYLOAD = {
    "title": "Attendance Report",
    "report_type": "attendance",
    "params": {"from_date": (TODAY - datetime.timedelta(days=60)).isoformat(), "to_date": TODAY.isoformat()},
}


def _session():
    db = database.SessionLocal()
    database.set_session_tenant_slug(db, TENANT)
    return db


class ReportExportJobTests(unittest.TestCase):
    def setUp(self):
        db = _session()
        try:
            users = db.scalars(select(models.User).where(
                models.User.status == "active", models.User.employee_id.is_not(None))).all()
            owner = other = None
            for u in users:
                role = crud.get_user_primary_role(db, u.id)
                if role is not None and role.name == "Organization Owner / CEO" and owner is None:
                    owner = u
            if owner is None:
                self.skipTest(f"no owner user in {TENANT}")
            for u in users:
                if u.id != owner.id and u.company_id == owner.company_id:
                    other = u
                    break
            if other is None:
                self.skipTest("need a second user")
            db.expunge_all()
        finally:
            db.close()
        self.owner, self.other = owner, other
        self.actor = owner
        self.job_ids: list[uuid.UUID] = []

        def get_db():
            db = _session()
            try:
                yield db
            finally:
                db.close()

        main.app.dependency_overrides[database.get_db] = get_db
        main.app.dependency_overrides[deps.get_current_user] = lambda: self.actor
        self.addCleanup(main.app.dependency_overrides.clear)
        self.client = TestClient(main.app)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        if not self.job_ids:
            return
        db = _session()
        try:
            for job in db.scalars(select(models.ReportExportJob).where(models.ReportExportJob.id.in_(self.job_ids))):
                jobs._delete_file(job.file_path)
            db.execute(delete(models.Notification).where(models.Notification.entity_id.in_(self.job_ids)))
            db.execute(delete(models.ReportExportJob).where(models.ReportExportJob.id.in_(self.job_ids)))
            db.commit()
        finally:
            db.close()

    def _create(self, payload=PAYLOAD) -> dict:
        with mock.patch.object(jobs, "submit") as submit:
            r = self.client.post("/api/reports/export-jobs", json=payload)
        self.assertEqual(r.status_code, 202, r.text)
        body = r.json()
        self.job_ids.append(uuid.UUID(body["id"]))
        submit.assert_called_once_with(TENANT, uuid.UUID(body["id"]))
        return body

    def test_job_file_matches_sync_csv_and_only_owner_downloads(self):
        body = self._create()
        self.assertEqual(body["status"], "queued")
        self.assertIsNone(body["download_url"])
        job_id = uuid.UUID(body["id"])

        # The worker, synchronously (what the pool thread does).
        self.assertEqual(jobs.run_job(TENANT, job_id), "done")
        self.assertIsNone(jobs.run_job(TENANT, job_id), "a finished job must not be claimed again")

        status = self.client.get(f"/api/reports/export-jobs/{job_id}").json()
        self.assertEqual(status["status"], "done", status)
        self.assertIsNotNone(status["download_url"])

        sync = self.client.post("/api/reports/export/csv", json=PAYLOAD)
        self.assertEqual(sync.status_code, 200, sync.text)
        dl = self.client.get(status["download_url"])
        self.assertEqual(dl.status_code, 200, dl.text[:300])
        self.assertEqual(dl.content, sync.content, "background CSV differs from the synchronous export")
        self.assertEqual(status["row_count"], int(sync.headers["X-Row-Count"]))
        self.assertEqual(dl.headers["X-Row-Count"], sync.headers["X-Row-Count"])
        self.assertIn("attachment", dl.headers.get("content-disposition", ""))

        # The owner was notified.
        db = _session()
        try:
            note = db.scalar(select(models.Notification).where(models.Notification.entity_id == job_id))
            self.assertIsNotNone(note)
            self.assertEqual(note.user_id, self.owner.id)
            self.assertEqual(note.entity_type, "report_export")
            # Not reachable through /media.
            job = db.get(models.ReportExportJob, job_id)
            self.assertTrue(winlong_path(jobs.absolute_path(job.file_path)).is_file())
        finally:
            db.close()
        self.assertIn(self.client.get(f"/api/media/{job.file_path}",
                                      headers={"Authorization": "Bearer x"}).status_code, (401, 404))

        # Anyone else: 404 on status and download.
        self.actor = self.other
        self.assertEqual(self.client.get(f"/api/reports/export-jobs/{job_id}").status_code, 404)
        self.assertEqual(self.client.get(f"/api/reports/export-jobs/{job_id}/download").status_code, 404)

    def test_access_rules_and_validation(self):
        self.assertEqual(self.client.post("/api/reports/export-jobs",
                                          json={**PAYLOAD, "report_type": "nope"}).status_code, 422)
        bad = {**PAYLOAD, "params": {"from_date": TODAY.isoformat(),
                                     "to_date": (TODAY - datetime.timedelta(days=3)).isoformat()}}
        self.assertEqual(self.client.post("/api/reports/export-jobs", json=bad).status_code, 422)
        # Same rule as /export/csv for a report the caller can't open.
        self.actor = self.other
        restricted = next((t for t in ("people", "payroll", "recruitment")
                           if not self._access(self.other).allows(t)), None)
        if restricted:
            r = self.client.post("/api/reports/export-jobs", json={**PAYLOAD, "report_type": restricted})
            self.assertEqual(r.status_code, 403, r.text)

    def _access(self, user):
        db = _session()
        try:
            return crud.report_access(db, db.get(models.User, user.id))
        finally:
            db.close()

    def test_not_ready_and_failed_job(self):
        body = self._create({**PAYLOAD, "params": {**PAYLOAD["params"], "employee_id": "not-a-uuid"}})
        job_id = uuid.UUID(body["id"])
        self.assertEqual(self.client.get(f"/api/reports/export-jobs/{job_id}/download").status_code, 409)
        self.assertEqual(jobs.run_job(TENANT, job_id), "failed")
        status = self.client.get(f"/api/reports/export-jobs/{job_id}").json()
        self.assertEqual(status["status"], "failed")
        self.assertIn("employee_id", status["error"])

    def test_sweeper_recovers_stale_running_job(self):
        body = self._create()
        job_id = uuid.UUID(body["id"])
        db = _session()
        try:
            job = db.get(models.ReportExportJob, job_id)
            job.status, job.attempts = "running", 1
            job.heartbeat_at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=10)
            job.created_at = job.heartbeat_at
            db.commit()
        finally:
            db.close()
        with mock.patch.object(jobs, "submit") as submit:
            result = jobs.sweep(TENANT)
        self.assertGreaterEqual(result["requeued"], 1)
        submit.assert_any_call(TENANT, job_id)
        self.assertEqual(jobs.run_job(TENANT, job_id), "done")

    # ── batched reads / formats / storage (Guide s7) ───────────────────────

    def _owner_session(self):
        """A session set up the way the worker sets one up for the owner."""
        database.set_tenant_context(TENANT)
        db = _session()
        user = db.get(models.User, self.owner.id)
        database.set_session_current_user(db, user.id)
        return db, user

    @staticmethod
    def _old_csv(db, user, report_type, params, drill=None) -> tuple[bytes, int]:
        """What /export/csv sends: the in-memory build (screen / PDF path)."""
        data = report_export.build_report_data(db, user, report_type, params, drill)
        return b"".join(reports_router.iter_csv(data["columns"], data["rows"])), len(data["rows"])

    @staticmethod
    def _batched(db, user, report_type, params, drill=None, batch_rows=jobs.EXPORT_BATCH_ROWS,
                 fmt="csv") -> tuple[bytes, int]:
        columns, batches = report_export.iter_report_batches(db, user, report_type, params, drill,
                                                             batch_rows=batch_rows)
        out = io.BytesIO()
        count = jobs.write_export(fmt, out, columns, batches)
        return out.getvalue(), count

    def test_batched_export_equals_in_memory_for_every_report_type(self):
        """Every report type, two ranges, the production batch size and a
        tiny one (many batch boundaries, per-batch lookups): byte-identical
        to the /export/csv output."""
        year = {"from_date": (TODAY - datetime.timedelta(days=365)).isoformat(), "to_date": TODAY.isoformat()}
        db, user = self._owner_session()
        try:
            for report_type in report_export.REPORT_TYPES:
                for params in (PAYLOAD["params"], year):
                    old, n = self._old_csv(db, user, report_type, params)
                    for batch_rows in (jobs.EXPORT_BATCH_ROWS, 7):
                        with self.subTest(report=report_type, range=params["from_date"], batch=batch_rows):
                            new, count = self._batched(db, user, report_type, params, batch_rows=batch_rows)
                            self.assertEqual(count, n)
                            self.assertEqual(new, old)
            # A chart drill-down narrows both the same way.
            data = report_export.build_report_data(db, user, "people", year)
            if data["rows"]:
                drill = ("Department", data["rows"][0][2])
                old, n = self._old_csv(db, user, "people", year, drill)
                new, count = self._batched(db, user, "people", year, drill, batch_rows=3)
                self.assertEqual((new, count), (old, n))
                self.assertLess(n, len(data["rows"]) + 1)
        finally:
            db.rollback()
            db.close()

    def test_export_reads_the_db_in_batches(self):
        """The report query runs on a server-side cursor (stream_results)
        and arrives in batches of at most batch_rows -- never all at once."""
        year = {"from_date": (TODAY - datetime.timedelta(days=365)).isoformat(), "to_date": TODAY.isoformat()}
        db, user = self._owner_session()
        try:
            totals = {t: len(report_export.build_report_data(db, user, t, year)["rows"])
                      for t in ("work-entry", "timesheet", "people", "attendance")}
            report_type = max(totals, key=totals.get)
            total = totals[report_type]
            if total < 20:
                self.skipTest(f"no report with enough rows in {TENANT}")
            batch_rows = max(5, total // 6)
            streamed = []

            def spy(conn, cursor, statement, parameters, context, executemany):
                if context is not None and context.execution_options.get("stream_results"):
                    streamed.append(statement)

            engine = db.get_bind()
            event.listen(engine, "before_cursor_execute", spy)
            try:
                columns, batches = report_export.iter_report_batches(db, user, report_type, year,
                                                                     batch_rows=batch_rows)
                sizes = [len(b) for b in batches]
            finally:
                event.remove(engine, "before_cursor_execute", spy)
            self.assertEqual(len(streamed), 1, "the report query should be streamed (server-side cursor)")
            self.assertEqual(sum(sizes), total)
            self.assertEqual(len(sizes), math.ceil(total / batch_rows))
            self.assertLessEqual(max(sizes), batch_rows)
            self.assertLess(max(sizes), total, "peak rows held must be below the total")
            # The bounded JSON reports stay on the in-memory path (listed).
            self.assertEqual(set(report_export.IN_MEMORY_REPORT_TYPES),
                             {"compliance", "overtime", "leave-withdrawals"})
        finally:
            db.rollback()
            db.close()

    def test_xlsx_job_has_the_same_values(self):
        from openpyxl import load_workbook

        year = {"from_date": (TODAY - datetime.timedelta(days=365)).isoformat(), "to_date": TODAY.isoformat()}
        payload = {**PAYLOAD, "title": "Work Entry Report", "report_type": "work-entry", "params": year,
                   "format": "xlsx"}
        body = self._create(payload)
        self.assertEqual(body["format"], "xlsx")
        self.assertTrue(body["file_name"].endswith(".xlsx"))
        job_id = uuid.UUID(body["id"])
        self.assertEqual(jobs.run_job(TENANT, job_id), "done")
        status = self.client.get(f"/api/reports/export-jobs/{job_id}").json()
        dl = self.client.get(status["download_url"])
        self.assertEqual(dl.status_code, 200, dl.text[:300])
        self.assertTrue(dl.headers["content-type"].startswith(report_export.XLSX_MEDIA_TYPE))
        self.assertIn(".xlsx", dl.headers.get("content-disposition", ""))

        ws = load_workbook(io.BytesIO(dl.content), read_only=True).active
        got = [["" if v is None else v for v in row] for row in ws.iter_rows(values_only=True)]
        db, user = self._owner_session()
        try:
            data = report_export.build_report_data(db, user, "work-entry", year)
        finally:
            db.rollback()
            db.close()
        self.assertEqual(got[0], data["columns"])
        self.assertEqual(got[1:], data["rows"])
        self.assertEqual(status["row_count"], len(data["rows"]))
        self.assertEqual(self.client.post("/api/reports/export-jobs",
                                          json={**PAYLOAD, "format": "pdf"}).status_code, 422)

    def test_xlsx_cells_are_literal_text(self):
        from openpyxl import load_workbook

        out = io.BytesIO()
        report_export.write_xlsx(out, ["A", "B"], iter([["=1+1", "x\x01y"], ["₹1,200", ""]]), "My: Report?")
        wb = load_workbook(io.BytesIO(out.getvalue()))
        ws = wb.active
        self.assertEqual(ws.title, "My  Report")
        self.assertEqual(ws["A2"].value, "=1+1")
        self.assertEqual(ws["A2"].data_type, "s")
        self.assertEqual(ws["B2"].value, "xy")
        self.assertEqual(ws["A3"].value, "₹1,200")

    def test_s3_storage_backend(self):
        """EXPORT_STORAGE_BACKEND=s3 (a stub S3 client): the file is uploaded
        to the bucket, nothing stays on disk, the owner's download streams
        the same bytes, others still 404, cleanup deletes the object."""
        fake = _FakeS3()
        export_storage.set_storage(export_storage.S3ExportStorage(fake, "exports", "pfx"))
        self.addCleanup(export_storage.set_storage, None)

        body = self._create()
        job_id = uuid.UUID(body["id"])
        self.assertEqual(jobs.run_job(TENANT, job_id), "done")
        key = f"pfx/{jobs.EXPORT_SUBDIR}/{TENANT}/{job_id}.csv"
        self.assertIn(("exports", key), fake.objects)
        self.assertEqual(fake.objects[("exports", key)][1], {"ContentType": "text/csv; charset=utf-8"})
        self.assertFalse(winlong_path(jobs.absolute_path(f"{jobs.EXPORT_SUBDIR}/{TENANT}/{job_id}.csv")).exists())

        status = self.client.get(f"/api/reports/export-jobs/{job_id}").json()
        dl = self.client.get(status["download_url"])
        self.assertEqual(dl.status_code, 200, dl.text[:300])
        sync = self.client.post("/api/reports/export/csv", json=PAYLOAD)
        self.assertEqual(dl.content, sync.content)
        self.assertIn("attachment", dl.headers.get("content-disposition", ""))
        self.assertEqual(dl.headers["X-Row-Count"], sync.headers["X-Row-Count"])

        self.actor = self.other
        self.assertEqual(self.client.get(f"/api/reports/export-jobs/{job_id}/download").status_code, 404)
        self.actor = self.owner

        # The object vanished (e.g. bucket lifecycle rule) -> 410, not 500.
        fake.objects.clear()
        self.assertEqual(self.client.get(status["download_url"]).status_code, 410)
        # Deleting a missing object is fine (sweeper / cleanup).
        jobs._delete_file(f"{jobs.EXPORT_SUBDIR}/{TENANT}/{job_id}.csv")


class _S3Missing(Exception):
    response = {"Error": {"Code": "NoSuchKey"}}


class _FakeBody:
    def __init__(self, data: bytes):
        self._data = data

    def iter_chunks(self, size):
        for i in range(0, len(self._data), size):
            yield self._data[i:i + size]

    def close(self):
        pass


class _FakeS3:
    """The boto3 S3 client methods export_storage uses, in memory."""

    def __init__(self):
        self.objects: dict[tuple[str, str], tuple[bytes, dict | None]] = {}

    def upload_file(self, filename, bucket, key, ExtraArgs=None):  # noqa: N803 - boto3 names
        with open(filename, "rb") as f:
            self.objects[(bucket, key)] = (f.read(), ExtraArgs)

    def get_object(self, Bucket, Key):  # noqa: N803
        if (Bucket, Key) not in self.objects:
            raise _S3Missing()
        data = self.objects[(Bucket, Key)][0]
        return {"Body": _FakeBody(data), "ContentLength": len(data)}

    def head_object(self, Bucket, Key):  # noqa: N803
        if (Bucket, Key) not in self.objects:
            raise _S3Missing()
        return {}

    def delete_object(self, Bucket, Key):  # noqa: N803
        self.objects.pop((Bucket, Key), None)


if __name__ == "__main__":
    unittest.main()
