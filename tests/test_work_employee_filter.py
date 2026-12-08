"""GET /api/work-entries and /api/timesheets ?employee_id=: one employee's rows
(Work > employee detail screen), still limited to what the caller may see.

    cd backend && venv/Scripts/python -m unittest tests.test_work_employee_filter -v

Real routes against the dev DB inside a transaction that is ALWAYS rolled back.
"""

from __future__ import annotations

import datetime
import os
import sys
import unittest
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sqlalchemy import select  # noqa: E402

from app import crud, models  # noqa: E402
from tests.test_qa_employees_org import IC, _QABase  # noqa: E402

DAY = datetime.date(2026, 9, 23)


class WorkEmployeeFilter(_QABase):
    def setUp(self):
        super().setUp()
        self.project = self.db.scalar(select(models.Project).where(models.Project.company_id == self.company_id).limit(1))
        if self.project is None:
            self.skipTest("no project")
        self.alice = self.new_employee(first_name="Alice")
        self.bob = self.new_employee(first_name="Bob")
        for emp, hours in ((self.alice, 3), (self.bob, 5)):
            ts = crud.create_timesheet(self.db, self.company_id, emp.id, DAY - datetime.timedelta(days=DAY.weekday()),
                                       0.0, 0.0, status="draft")
            crud.create_work_entry(self.db, ts.id, self.project.id, DAY, category="General", hours=hours,
                                   description=f"{emp.first_name} work", task_name=f"{emp.first_name} task")
        self.db.flush()

    def get(self, path, **params):
        params.setdefault("from_date", str(DAY))
        params.setdefault("to_date", str(DAY))
        r = self.client.get(path, params=params)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_owner_gets_only_that_employee(self):
        rows = self.get("/api/work-entries", employee_id=str(self.alice.id))
        self.assertEqual({r["employee_id"] for r in rows}, {str(self.alice.id)})
        self.assertEqual([r["description"] for r in rows], ["Alice work"])
        sheets = self.get("/api/timesheets", employee_id=str(self.bob.id))
        self.assertEqual({s["employee_id"] for s in sheets}, {str(self.bob.id)})
        # Without the filter both are there, as before.
        both = {r["employee_id"] for r in self.get("/api/work-entries")}
        self.assertTrue({str(self.alice.id), str(self.bob.id)} <= both)

    def test_self_service_user_never_sees_someone_else(self):
        self.as_(self.login(self.alice, IC))
        self.assertEqual(self.get("/api/work-entries", employee_id=str(self.bob.id)), [])
        self.assertEqual(self.get("/api/timesheets", employee_id=str(self.bob.id)), [])
        own = self.get("/api/work-entries", employee_id=str(self.alice.id))
        self.assertEqual([r["description"] for r in own], ["Alice work"])
        self.assertEqual(self.get("/api/work-entries", employee_id=str(uuid.uuid4())), [])
        # employee_ids never widens visibility either.
        ids = f"{self.alice.id},{self.bob.id}"
        self.assertEqual({r["employee_id"] for r in self.get("/api/work-entries", employee_ids=ids)},
                         {str(self.alice.id)})
        self.assertEqual(self.get("/api/work-entries/summary", employee_ids=ids)["count"], 1)

    def _keyset_pages_match_full_list(self):
        """Walking any of the module's lists 3 rows at a time by cursor
        yields exactly the unpaged list (first 12 rows), in order."""
        cid = self.company_id
        lists = [
            (lambda **k: crud.list_travel_requests(self.db, cid, **k), lambda r: r.from_date.isoformat()),
            (lambda **k: crud.list_expense_claims(self.db, cid, **k), lambda r: r.claim_date.isoformat()),
            (lambda **k: crud.list_overtime_requests(self.db, cid, **k), lambda r: r.created_at.isoformat()),
            (lambda **k: crud.list_timesheets(self.db, cid, **k), lambda r: r.week_start.isoformat()),
            (lambda **k: crud.list_work_entries(self.db, cid, **k), lambda r: r.entry_date.isoformat()),
        ]
        for fetch, key in lists:
            full = [r.id for r in fetch(limit=12)]
            paged, cursor = [], None
            while len(paged) < len(full):
                page = fetch(limit=3, cursor=cursor)
                if not page:
                    break
                paged += [r.id for r in page]
                cursor = crud.encode_cursor(key(page[-1]), page[-1].id)
            self.assertEqual(paged[:len(full)], full)
        counts = crud.travel_request_status_counts(self.db, cid)
        self.assertEqual(sum(counts.values()), len(crud.list_travel_requests(self.db, cid)))
        summary = crud.expense_claim_summary(self.db, cid)
        self.assertEqual(sum(r["count"] for r in summary), len(crud.list_expense_claims(self.db, cid)))

    def test_cursor_paging_totals_and_rollup(self):
        ids = f"{self.alice.id},{self.bob.id}"
        seen, cursor = [], None
        for _ in range(10):
            params = {"employee_ids": ids, "limit": "1", **({"cursor": cursor} if cursor else {})}
            r = self.client.get("/api/work-entries", params={"from_date": str(DAY), "to_date": str(DAY), **params})
            self.assertEqual(r.status_code, 200, r.text)
            seen += [row["id"] for row in r.json()]
            cursor = r.headers.get("x-next-cursor")
            if not cursor:
                break
        self.assertEqual(len(seen), 2)
        self.assertEqual(len(set(seen)), 2)
        totals = self.get("/api/work-entries/summary", employee_ids=ids)
        self.assertEqual((totals["count"], totals["hours"]), (2, 8.0))
        billable = self.get("/api/work-entries", employee_ids=ids, billable="false")
        self.assertTrue(all(not r["is_billable"] for r in billable))
        r = self.client.get("/api/work-entries/rollup", params={"employee_ids": ids, "period": "month"})
        self.assertEqual(r.status_code, 200, r.text)
        mine = {row["employee_id"]: row for row in r.json()}
        self.assertEqual(mine[str(self.bob.id)]["total_hours"], 5.0)
        self.assertEqual(mine[str(self.bob.id)]["period"], "2026-09-01")
        # Rollup keyset (period DESC, name, id): one row per page walks the
        # exact unpaged order -- Alice before Bob in the same month.
        full = [(x["period"], x["employee_id"]) for x in r.json()]
        walked, cursor = [], None
        for _ in range(10):
            pg = self.client.get("/api/work-entries/rollup", params={
                "employee_ids": ids, "period": "month", "limit": "1", **({"cursor": cursor} if cursor else {})})
            self.assertEqual(pg.status_code, 200, pg.text)
            walked += [(x["period"], x["employee_id"]) for x in pg.json()]
            cursor = pg.headers.get("x-next-cursor")
            if not cursor:
                break
        self.assertEqual(walked, full)
        self.assertEqual(full, [("2026-09-01", str(self.alice.id)), ("2026-09-01", str(self.bob.id))])
        # Overtime ?id= returns just that record (none here -> empty list).
        r = self.client.get("/api/overtime-requests", params={"id": str(uuid.uuid4()), "limit": "1"})
        self.assertIn(r.status_code, (200, 404), r.text)
        if r.status_code == 200:
            self.assertEqual(r.json(), [])
        sheets = self.client.get("/api/timesheets", params={"employee_ids": ids, "limit": "1"})
        self.assertEqual(sheets.status_code, 200, sheets.text)
        self.assertEqual(len(sheets.json()), 1)
        self.assertTrue(sheets.headers.get("x-next-cursor"))
        bad = self.client.get("/api/work-entries", params={"cursor": "nope", "limit": "5"})
        self.assertEqual(bad.status_code, 400)
        # Travel / expense lists and summaries answer too (shape only).
        for path in ("/api/travel-requests/summary", "/api/expense-reports/summary"):
            r = self.client.get(path)
            self.assertIn(r.status_code, (200, 404), r.text)
        self._keyset_pages_match_full_list()
        r = self.client.get("/api/travel-requests", params={"limit": "1", "q": "zz-no-such-trip"})
        self.assertIn(r.status_code, (200, 404), r.text)
        if r.status_code == 200:
            self.assertEqual(r.json(), [])


if __name__ == "__main__":
    unittest.main()
