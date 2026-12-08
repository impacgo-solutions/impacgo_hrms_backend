"""Server-side search / filter params on the Documents, Learning and
Performance lists: document-records, policy-documents, certifications,
courses and okrs.

Real dev DB (tenant acme) inside a transaction that is always rolled back --
same base as tests.test_qa_payroll.

    cd backend && venv/Scripts/python -m pytest tests/test_documents_learning_search.py -q
"""

from __future__ import annotations

import datetime
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import crud, models  # noqa: E402
from tests.test_qa_payroll import PayrollQABase  # noqa: E402

D = datetime.date


class DocumentsLearningSearchTests(PayrollQABase):
    def setUp(self):
        super().setUp()
        self.emp = self.emps[0]
        self.as_("owner")

    def _get(self, path, **params):
        r = self.client.get(path, params=params)
        self.assertEqual(r.status_code, 200, r.text)
        return r

    def _ids(self, resp):
        return {row["id"] for row in resp.json()}

    # ── document-records ──
    def test_document_records_q_type_status(self):
        marker = "ZqDocProbe"
        hit = crud.create_document_record(self.db, self.emp.id, marker, "verified", D(2031, 1, 5), None)
        other = crud.create_document_record(self.db, self.emp.id, "ZqOtherKind", "pending", D(2031, 1, 6), None)
        self.db.flush()
        ids = lambda **p: self._ids(self._get("/api/document-records", limit=500, **p))
        self.assertEqual(ids(q=marker.lower()) & {str(hit.id), str(other.id)}, {str(hit.id)})
        self.assertIn(str(hit.id), ids(type=marker.upper()))
        self.assertNotIn(str(other.id), ids(type=marker))
        self.assertIn(str(other.id), ids(status="PENDING"))
        self.assertNotIn(str(hit.id), ids(status="pending"))
        # Employee code matches; LIKE wildcards are literal.
        self.assertIn(str(hit.id), ids(q=self.emp.employee_code))
        self.assertEqual(ids(q="zq%probe"), set())
        self.assertEqual(ids(q="zq_docprobe"), set())

    def test_document_records_cursor_keeps_filters(self):
        marker = "ZqPageProbe"
        made = [
            crud.create_document_record(self.db, self.emp.id, marker, "verified", D(2031, 3, d), None)
            for d in (1, 2, 3)
        ]
        self.db.flush()
        first = self._get("/api/document-records", q=marker, limit=2)
        self.assertEqual(len(first.json()), 2)
        cursor = first.headers["x-next-cursor"]
        second = self._get("/api/document-records", q=marker, limit=2, cursor=cursor)
        self.assertEqual(self._ids(first) | self._ids(second), {str(m.id) for m in made})

    def test_document_records_unfiltered_unchanged(self):
        base = self._get("/api/document-records", limit=500)
        blank = self._get("/api/document-records", limit=500, q="  ")
        self.assertEqual(self._ids(base), self._ids(blank))

    # ── policy-documents ──
    def test_policy_documents_q(self):
        doc = crud.create_policy_document(
            self.db, self.cid, "policy", "ZqPolicyProbe handbook", "9.9", None, None, file_url=None)
        self.db.flush()
        names = lambda **p: {r["name"] for r in self._get("/api/policy-documents", **p).json()}
        self.assertIn(doc.name, names(q="zqpolicyprobe"))
        self.assertIn(doc.name, names(q="9.9"))
        self.assertEqual(names(q="zq%policy"), set())
        self.assertGreaterEqual(len(names()), 1)

    # ── certifications ──
    def test_certifications_q_and_status(self):
        today = datetime.date.today()
        soon = crud.create_certification(
            self.db, self.emp.id, "ZqCertSoon", "ZqIssuer", today - datetime.timedelta(days=300),
            today + datetime.timedelta(days=10))
        far = crud.create_certification(
            self.db, self.emp.id, "ZqCertFar", None, None, today + datetime.timedelta(days=400))
        gone = crud.create_certification(
            self.db, self.emp.id, "ZqCertGone", None, None, today - datetime.timedelta(days=5))
        self.db.flush()
        ids = lambda **p: self._ids(self._get("/api/certifications", limit=500, **p))
        probe = {str(soon.id), str(far.id), str(gone.id)}
        self.assertEqual(ids(q="zqcert") & probe, probe)
        self.assertEqual(ids(q="zqissuer") & probe, {str(soon.id)})
        self.assertIn(str(soon.id), ids(q=self.emp.employee_code))
        self.assertEqual(ids(q="zq%cert"), set())
        self.assertEqual(ids(q="zqcert", status="expiring_soon") & probe, {str(soon.id), str(gone.id)})
        self.assertEqual(ids(q="zqcert", status="expired") & probe, {str(gone.id)})
        self.assertEqual(ids(q="zqcert", status="valid") & probe, {str(far.id)})
        self.assertEqual(ids(q="zqcert", status="active") & probe, {str(soon.id), str(far.id)})
        r = self.client.get("/api/certifications", params={"status": "bogus"})
        self.assertEqual(r.status_code, 422)

    # ── courses ──
    def test_courses_q_and_category(self):
        course = crud.create_training_course(
            self.db, self.cid, "ZqCourseProbe", "internal", "ZqCategory", None, "2 hrs")
        self.db.flush()
        names = lambda **p: {c["name"] for c in self._get("/api/courses", **p).json()}
        self.assertIn("ZqCourseProbe", names(q="zqcourseprobe"))
        self.assertEqual(names(q="zqcourse_probe"), set())
        self.assertEqual(names(category="zqcategory"), {"ZqCourseProbe"})
        self.assertEqual(names(q="nomatchzz", category="ZqCategory"), set())
        self.assertIsNotNone(course)

    # ── okrs ──
    def test_okrs_q_level_owner_status(self):
        a = crud.create_okr(self.db, self.cid, "company", "ZqOkrAlpha", "Zq Owner", owner_employee_id=self.emp.id)
        b = crud.create_okr(self.db, self.cid, "team", "ZqOkrBeta", "Someone Else")
        b.progress_pct = 100
        self.db.flush()
        ids = lambda **p: self._ids(self._get("/api/okrs", limit=500, **p))
        both = {str(a.id), str(b.id)}
        self.assertEqual(ids(q="zqokr") & both, both)
        self.assertEqual(ids(q="zq owner") & both, {str(a.id)})
        self.assertEqual(ids(q="zq%okr"), set())
        self.assertEqual(ids(q="zqokr", level="TEAM") & both, {str(b.id)})
        self.assertEqual(ids(owner_employee_id=str(self.emp.id)) & both, {str(a.id)})
        self.assertEqual(ids(q="zqokr", status="completed") & both, {str(b.id)})
        self.assertEqual(ids(q="zqokr", status="not_started") & both, {str(a.id)})
        self.assertEqual(ids(q="zqokr", status="in_progress") & both, set())

    def test_other_company_rows_never_returned(self):
        # Every query stays inside the caller's company: a random company id
        # has no rows even for an empty search.
        self.assertEqual(
            crud.list_okrs(self.db, uuid.uuid4(), search="zq"), [])
        self.assertEqual(
            crud.list_certifications(self.db, uuid.uuid4(), search="zq", status="valid"), [])
        self.assertEqual(
            crud.list_document_records(self.db, uuid.uuid4(), search="zq"), [])
        self.assertEqual(
            crud.list_training_courses(self.db, uuid.uuid4(), search="zq"), [])
        self.assertEqual(
            crud.list_policy_documents(self.db, uuid.uuid4(), "policy", search="zq"), [])
