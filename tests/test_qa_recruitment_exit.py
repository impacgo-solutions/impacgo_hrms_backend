"""QA fixes -- Recruitment & other HR modules (M-38, M-40, L-26..L-30).

    cd backend && venv/Scripts/python -m unittest tests.test_qa_recruitment_exit -v

Real routes against the dev DB (tenant acme) in an always-rolled-back
transaction.
"""

from __future__ import annotations

import datetime
import os
import sys
import unittest
import uuid
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from pydantic import ValidationError  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import crud, schemas  # noqa: E402
from tests.test_qa_employees_org import IC, _QABase  # noqa: E402


class RecruitmentInput(_QABase):
    def test_m40_empty_requisition_and_candidate(self):
        self.assertEqual(self.client.post("/api/recruitment/requisitions", json={}).status_code, 422)
        self.assertEqual(self.client.post("/api/recruitment/candidates", json={}).status_code, 422)
        self.assertEqual(self.client.post("/api/recruitment/candidates", json={"name": "  "}).status_code, 422)

    def test_m38_malformed_values_are_422_not_500(self):
        cases = [
            ("put", "/api/recruitment/settings", {"offer_expiry_days": "abc"}),
            ("post", "/api/recruitment/requisitions", {"designation_title": "QA Dev", "positions_count": "many"}),
            ("post", "/api/recruitment/requisitions", {"designation_title": "QA Dev", "requested_by": "nope"}),
            ("post", "/api/recruitment/candidates", {"name": "QA Cand", "years_experience": "ten"}),
        ]
        for method, path, body in cases:
            r = getattr(self.client, method)(path, json=body)
            self.assertEqual(r.status_code, 422, f"{path} {body} -> {r.status_code} {r.text[:200]}")

    def test_l26_permission_checked_before_state(self):
        r = self.client.post("/api/recruitment/requisitions", json={"designation_title": "QA Opening"})
        self.assertEqual(r.status_code, 201, r.text)
        req_id = r.json()["id"]
        self.as_(self.login(self.new_employee(), IC))
        resp = self.client.post(f"/api/recruitment/requisitions/{req_id}/create-opening")
        self.assertEqual(resp.status_code, 403, resp.text)


class RecruitmentPaging(_QABase):
    """Keyset cursor (X-Next-Cursor) on the legacy list endpoints and stable
    offset pages on the workflow ones: walking the pages gives exactly the
    full list, in order, with no repeats or gaps."""

    def _walk(self, path, page=2, **params):
        rows, cursor = [], None
        for _ in range(1000):
            r = self.client.get(path, params={**params, "limit": page, **({"cursor": cursor} if cursor else {})})
            self.assertEqual(r.status_code, 200, f"{path}: {r.text[:200]}")
            rows += r.json()
            cursor = r.headers.get("x-next-cursor")
            if not cursor:
                return rows
            self.assertLessEqual(len(r.json()), page)
        self.fail(f"{path}: cursor never ended")

    def test_legacy_lists_cursor_walk_matches_full_list(self):
        for i in range(3):  # same posted_date -> exercises the id tie-breaker
            r = self.client.post("/api/job-openings", json={
                "title": f"QA Paging {i}", "employment_type": "full_time", "openings": 1})
            self.assertEqual(r.status_code, 201, r.text)
        for path, extra in (("/api/job-openings", {}), ("/api/job-openings", {"status": "open"}),
                            ("/api/offers", {}), ("/api/interviews", {}),
                            ("/api/hiring-requisitions", {}), ("/api/hiring-requisitions", {"status": "pending"})):
            full = self.client.get(path, params={**extra, "limit": 500})
            self.assertEqual(full.status_code, 200, full.text)
            self.assertEqual(self._walk(path, **extra), full.json(), f"{path} {extra}")
        self.assertTrue(all(o["status"] == "Open" for o in self.client.get(
            "/api/job-openings", params={"status": "open", "limit": 500}).json()))
        for path in ("/api/job-openings", "/api/offers", "/api/interviews", "/api/hiring-requisitions"):
            self.assertEqual(self.client.get(path, params={"limit": 2, "cursor": "garbage"}).status_code, 400, path)

    def test_workflow_offset_pages_are_stable(self):
        for i in range(3):
            r = self.client.post("/api/recruitment/requisitions", json={"designation_title": f"QA Paged Req {i}"})
            self.assertEqual(r.status_code, 201, r.text)
        for path in ("/api/recruitment/requisitions", "/api/recruitment/job-openings", "/api/recruitment/offers",
                     "/api/recruitment/applications", "/api/recruitment/interviews", "/api/recruitment/preboarding"):
            full = self.client.get(path, params={"limit": 200}).json()
            paged, offset = [], 0
            while offset < full["total"] and offset < 200:
                page = self.client.get(path, params={"limit": 2, "offset": offset}).json()
                self.assertEqual(page["total"], full["total"], path)
                paged += page["items"]
                offset += 2
            self.assertEqual([x["id"] for x in paged], [x["id"] for x in full["items"]], path)

    # ── keyset cursor (next_cursor) on the /api/recruitment lists ──
    _WORKFLOW_LISTS = ("/api/recruitment/requisitions", "/api/recruitment/job-openings",
                       "/api/recruitment/applications", "/api/recruitment/interviews",
                       "/api/recruitment/offers", "/api/recruitment/preboarding")

    def _walk_cursor(self, path, page=2, **params):
        """Follow next_cursor to the end; returns the ids in page order. A
        page may come back short (requisitions' scan cap) but never longer."""
        ids, cursor = [], None
        for _ in range(2000):
            r = self.client.get(path, params={**params, "limit": page, **({"cursor": cursor} if cursor else {})})
            self.assertEqual(r.status_code, 200, f"{path}: {r.text[:200]}")
            body = r.json()
            self.assertLessEqual(len(body["items"]), page, path)
            ids += [x["id"] for x in body["items"]]
            cursor = body.get("next_cursor")
            if not cursor:
                return ids
        self.fail(f"{path}: cursor never ended")

    def _full(self, path, **params):
        body = self.client.get(path, params={**params, "limit": 200}).json()
        self.assertLessEqual(body["total"], 200, path)
        self.assertIsNone(body["next_cursor"], path)
        return [x["id"] for x in body["items"]]

    def _seed_nulls_and_ties(self):
        """Within the rolled-back transaction: NULL sort keys and exact ties
        on every list (ids returned to check they're really in the walk)."""
        from app import models
        db, cid = self.db, self.company_id
        ts = datetime.datetime(2026, 5, 4, 10, 30, 15, 123456, tzinfo=datetime.timezone.utc)
        seeded = {}
        # Requisitions: 3 share created_at (one decided, two not -> id
        # tie-break), one with no created_at at all.
        reqs = []
        for i in range(4):
            r = self.client.post("/api/recruitment/requisitions", json={"designation_title": f"QA Cursor Req {i}"})
            self.assertEqual(r.status_code, 201, r.text)
            reqs.append(db.get(models.HiringRequisition, uuid.UUID(r.json()["id"])))
        for r, (created, decided) in zip(reqs, ((ts, ts), (ts, None), (ts, None), (None, None))):
            r.created_at, r.decided_at = created, decided
        seeded["/api/recruitment/requisitions"] = [str(r.id) for r in reqs]
        # Openings (NOT NULL keys): three share posted_date AND title.
        ops = db.scalars(select(models.JobOpening).where(models.JobOpening.company_id == cid,
                                                         models.JobOpening.deleted_at.is_(None)).limit(3)).all()
        for o in ops:
            o.posted_date, o.title = datetime.date(2026, 5, 4), "QA Cursor Tie"
        seeded["/api/recruitment/job-openings"] = [str(o.id) for o in ops]
        apps = db.scalars(select(models.JobApplication).join(models.JobOpening, models.JobOpening.id ==
                                                             models.JobApplication.opening_id)
                          .where(models.JobOpening.company_id == cid, models.JobApplication.deleted_at.is_(None))
                          .order_by(models.JobApplication.id).limit(5)).all()
        for a, v in zip(apps, (ts, ts, None, None, ts - datetime.timedelta(days=1))):
            a.current_stage_entered_at = v
        seeded["/api/recruitment/applications"] = [str(a.id) for a in apps]
        ivs = db.scalars(select(models.Interview).join(models.JobApplication, models.JobApplication.id ==
                                                       models.Interview.application_id)
                         .join(models.JobOpening, models.JobOpening.id == models.JobApplication.opening_id)
                         .where(models.JobOpening.company_id == cid).limit(4)).all()
        for iv, v in zip(ivs, (ts, ts, None, None)):
            iv.scheduled_at = v
        seeded["/api/recruitment/interviews"] = [str(i.id) for i in ivs]
        # Offers (NOT NULL keys): copies tie on offer_date + version.
        offers = []
        for a in apps[:3]:
            o = models.Offer(id=uuid.uuid4(), application_id=a.id, offered_ctc=1, offer_date=datetime.date(2026, 5, 4),
                             status="draft", version=2)
            db.add(o)
            offers.append(o)
        seeded["/api/recruitment/offers"] = [str(o.id) for o in offers]
        # Preboardings: two share joining_date, two have none (NULLS LAST).
        taken = set(db.scalars(select(models.Preboarding.application_id)))
        pbs = []
        for a, d in zip([a for a in apps if a.id not in taken],
                        (datetime.date(2026, 6, 1), datetime.date(2026, 6, 1), None, None, datetime.date(2026, 1, 1))):
            p = models.Preboarding(id=uuid.uuid4(), company_id=cid, application_id=a.id, candidate_id=a.candidate_id,
                                   status="in_progress", joining_date=d, joiner_details={})
            db.add(p)
            pbs.append(p)
        seeded["/api/recruitment/preboarding"] = [str(p.id) for p in pbs]
        db.flush()
        return seeded

    def test_workflow_cursor_walk_matches_full_list(self):
        seeded = self._seed_nulls_and_ties()
        for path in self._WORKFLOW_LISTS:
            full = self._full(path)
            for sid in seeded[path]:
                self.assertIn(sid, full, f"{path}: seeded row missing")
            for page in (1, 2, 3):
                self.assertEqual(self._walk_cursor(path, page=page), full, f"{path} page={page}")
            # A filtered list walks the same way.
            if path.endswith("/requisitions"):
                self.assertEqual(self._walk_cursor(path, search="QA Cursor Req"), self._full(path, search="QA Cursor Req"))
            # offset still works and hands out a cursor that continues it.
            first = self.client.get(path, params={"limit": 2, "offset": 1}).json()
            self.assertEqual([x["id"] for x in first["items"]], full[1:3], path)
            if first["next_cursor"]:
                rest = self.client.get(path, params={"limit": 200, "cursor": first["next_cursor"]}).json()
                self.assertEqual([x["id"] for x in rest["items"]], full[3:], path)

    def test_requisitions_without_view_access_scan_pages(self):
        """No recruitment view: rows are filtered per row in Python; tiny scan
        batches / cap force multi-batch scans and short pages."""
        from app import models
        from app import recruitment_workflow as rw
        ts = datetime.datetime(2026, 5, 4, 10, 30, tzinfo=datetime.timezone.utc)
        me = self.new_employee()
        user = self.login(me, IC)
        self.as_(user)
        mine = []
        for i, v in enumerate((ts, ts, None, ts, None)):
            r = models.HiringRequisition(id=uuid.uuid4(), requested_by=me.id, status="draft", company_id=self.company_id,
                                         designation_title=f"QA Own Req {i}", created_at=v, positions_count=1)
            self.db.add(r)
            mine.append(r)
        # Interleave rows this user may NOT see (someone else's drafts, and
        # pending ones it doesn't approve: SQL lets those through, Python drops them).
        other = self.new_employee()
        for i, st in enumerate(("draft", "pending", "pending", "draft")):
            self.db.add(models.HiringRequisition(id=uuid.uuid4(), requested_by=other.id, status=st,
                                                 company_id=self.company_id,
                                                 designation_title=f"QA Hidden {i}", created_at=ts, positions_count=1))
        self.db.flush()
        self.assertFalse(rw.make_ctx(self.db, user).can_view, "IC unexpectedly has recruitment view")
        path = "/api/recruitment/requisitions"
        full = self._full(path)
        self.assertTrue({str(r.id) for r in mine} <= set(full))
        self.assertFalse(any("QA Hidden" in x["designation_title"] for x in
                             self.client.get(path, params={"limit": 200}).json()["items"]))
        self.assertEqual(self._walk_cursor(path, page=2), full)
        with mock.patch.object(rw, "_REQ_SCAN_BATCH", 2), mock.patch.object(rw, "_REQ_SCAN_CAP", 3):
            for page in (1, 2, 3):
                self.assertEqual(self._walk_cursor(path, page=page), full, f"page={page}")
        self.assertEqual(self.client.get(path, params={"cursor": "garbage"}).status_code, 400)

    def test_keyset_helper_null_placement(self):
        """keyset_page == the full ORDER BY for every direction / NULLS
        placement, over a column that is mostly NULL with ties."""
        from app import models
        from app import recruitment_workflow as rw
        hr = models.HiringRequisition
        ts = datetime.datetime(2026, 5, 4, tzinfo=datetime.timezone.utc)
        for i, v in enumerate((ts, ts, None, ts + datetime.timedelta(seconds=1), None, ts)):
            r = self.client.post("/api/recruitment/requisitions", json={"designation_title": f"QA Keyset {i}"})
            self.assertEqual(r.status_code, 201, r.text)
            self.db.get(hr, uuid.UUID(r.json()["id"])).decided_at = v
        self.db.flush()
        q = select(hr).where(hr.designation_title.like("QA Keyset %"))
        for desc in (False, True):
            for nulls_first in (False, True):
                for keys in ((rw.SortKey(hr.decided_at, desc=desc, nulls_first=nulls_first),),
                             (rw.SortKey(hr.decided_at, desc=desc, nulls_first=nulls_first),
                              rw.SortKey(hr.designation_title, desc=not desc, nulls_first=nulls_first))):
                    full = list(self.db.scalars(q.order_by(*rw.keyset_order(keys, hr.id))))
                    for page in (1, 2, 4):
                        got, cursor = [], None
                        while True:
                            rows, cursor = rw.keyset_page(self.db, q, keys, hr.id, limit=page, cursor=cursor)
                            got += rows
                            if not cursor:
                                break
                        self.assertEqual([r.id for r in got], [r.id for r in full],
                                         f"desc={desc} nulls_first={nulls_first} keys={len(keys)} page={page}")

    def test_workflow_bad_cursor_is_400(self):
        wrong_shape = crud.encode_cursor('["x","y","z","w"]', uuid.uuid4())
        not_json = crud.encode_cursor("not json", uuid.uuid4())
        bad_value = crud.encode_cursor('[123, 4]', uuid.uuid4())
        for path in self._WORKFLOW_LISTS:
            for cursor in ("garbage", wrong_shape, not_json, bad_value):
                r = self.client.get(path, params={"limit": 2, "cursor": cursor})
                self.assertEqual(r.status_code, 400, f"{path} {cursor}: {r.status_code} {r.text[:200]}")


class OtherModules(_QABase):
    def test_l27_negative_counts(self):
        with self.assertRaises(ValidationError):
            schemas.ReviewCycleCreate(name="Q", from_date="2026-01-01", to_date="2026-03-01", participant_count=-1)
        with self.assertRaises(ValidationError):
            schemas.TrainingSessionCreate(title="T", session_date="2026-01-01", attendee_count=-3)

    def test_l28_certification_expiry(self):
        with self.assertRaises(ValidationError):
            schemas.CertificationCreate(employee_id=self.owner.employee_id, name="C",
                                        issue_date="2026-05-01", expiry_date="2026-04-01")

    def test_l29_course_duration(self):
        for bad in ("-5h", "0 hrs", "abc"):
            with self.assertRaises(ValidationError, msg=bad):
                schemas.CourseCreate(name="C", type="online", duration=bad, category="Tech")
        self.assertEqual(schemas.CourseCreate(name="C", type="online", duration="16 hrs", category="T").duration,
                         "16 hrs")

    def test_l30_skill_ratings_scoped(self):
        manager = self.new_employee()
        report = self.new_employee(reporting_manager_id=manager.id)
        outsider = self.new_employee()
        crud.upsert_skill_rating(self.db, report.id, "Python", "Advanced")
        crud.upsert_skill_rating(self.db, outsider.id, "Python", "Expert")
        self.db.flush()

        def seen():
            rows = self.client.get("/api/skill-ratings", params={"limit": 500})
            self.assertEqual(rows.status_code, 200, rows.text)
            return {r["employee_id"] for r in rows.json()}

        self.as_(self.login(manager, IC))
        ids = seen()
        self.assertIn(str(report.id), ids)
        self.assertNotIn(str(outsider.id), ids)
        self.as_(self.login(outsider, IC))
        self.assertEqual(seen(), {str(outsider.id)})
        self.as_(self.owner)
        self.assertTrue({str(report.id), str(outsider.id)} <= seen())


if __name__ == "__main__":
    unittest.main()
