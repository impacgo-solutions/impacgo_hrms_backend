"""Server-side search / filters for attendance, leave, regularizations and
overtime lists (q, status, department_id, branch_id, date range, leave type).

    cd backend && venv/Scripts/python -m pytest tests/test_attendance_leave_search.py -q

Real users in tenant acme (PeopleTestBase), router functions called
directly, inside a transaction that is ALWAYS rolled back.
"""

from __future__ import annotations

import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from app import crud, models  # noqa: E402
from app.routers import attendance as att_api  # noqa: E402
from app.routers import leave as leave_api  # noqa: E402
from app.routers import work as work_api  # noqa: E402
from tests.test_qa_attendance_work import DAY, _QABase  # noqa: E402


class AttendanceLeaveSearchTests(_QABase):
    def setUp(self):
        super().setUp()
        self.emps = list(self.db.scalars(
            select(models.Employee).where(
                models.Employee.company_id == self.company_id, models.Employee.is_active.is_(True),
            ).order_by(models.Employee.employee_code).limit(3)
        ).all())
        if len(self.emps) < 3:
            self.skipTest("needs 3 active employees")
        self.day = self.today - 340 * DAY
        ids = [e.id for e in self.emps]
        self.db.execute(delete(models.BreakRecord).where(models.BreakRecord.attendance_record_id.in_(
            select(models.AttendanceRecord.id).where(models.AttendanceRecord.attendance_date == self.day))))
        self.db.execute(delete(models.AttendanceRecord).where(models.AttendanceRecord.attendance_date == self.day))
        a, b, c = ids
        self.a, self.b, self.c = a, b, c
        rows = {
            a: dict(check_in=self.local(self.day, 9), check_out=self.local(self.day, 18), work_hours=9.0,
                    status="present"),
            b: dict(check_in=self.local(self.day, 10, 30), check_out=self.local(self.day, 18), work_hours=7.5,
                    status="late"),
            c: dict(status="absent", source="auto_absent"),
        }
        for emp_id, v in rows.items():
            v.setdefault("source", "web")
            self.db.add(models.AttendanceRecord(id=uuid.uuid4(), company_id=self.company_id,
                                                employee_id=emp_id, attendance_date=self.day, **v))
        self.db.flush()

    # -- helpers --
    def page(self, user=None, **kw):
        for k, v in dict(cursor=None, limit=50, employee_id=None, from_date=self.day, to_date=self.day,
                         active_only=False, sort_by=None, sort_dir=None).items():
            kw.setdefault(k, v)
        return att_api.list_attendance_records(db=self.db, current_user=user or self.owner, **kw)

    def ids(self, **kw):
        return [i["employee_id"] for i in self.page(**kw)["items"]]

    # -- attendance records --
    def test_q_matches_name_or_code_case_insensitively(self):
        emp = self.emps[0]
        self.assertEqual(self.ids(q=emp.employee_code.lower()), [self.a])
        self.assertEqual(self.ids(q=f"  {emp.first_name.upper()} "), [i for i in self.ids(q=emp.first_name)])
        self.assertIn(self.a, self.ids(q=emp.first_name))
        self.assertEqual(self.ids(q="zzz-no-such-employee"), [])

    def test_like_wildcards_are_escaped(self):
        for wild in ("%", "_", "\\", "%%", "a%", "_" * 3):
            with self.subTest(q=wild):
                self.assertEqual(self.ids(q=wild), [])

    def test_status_filter_matches_displayed_status(self):
        self.assertEqual(self.ids(status="On Time"), [self.a])
        self.assertEqual(self.ids(status="Late Check-In"), [self.b])
        self.assertEqual(self.ids(status="Absent"), [self.c])
        self.assertEqual(self.ids(status="On Leave"), [])
        # An approved leave turns the absent row into On Leave (as the
        # client's displayed status does) and out of Absent.
        lt = self.db.scalar(select(models.LeaveType).where(models.LeaveType.company_id == self.company_id))
        if lt is None:
            self.skipTest("no leave type")
        self.db.add(models.LeaveRequest(
            id=uuid.uuid4(), company_id=self.company_id, employee_id=self.c, leave_type_id=lt.id,
            from_date=self.day, to_date=self.day, days=1, status="approved"))
        self.db.flush()
        self.assertEqual(self.ids(status="On Leave"), [self.c])
        self.assertEqual(self.ids(status="Absent"), [])
        shown = {i["employee_id"]: i["status"] for i in self.page()["items"]}
        self.assertEqual(shown[self.c], "on_leave")

    def test_unknown_status_is_422(self):
        with self.assertRaises(HTTPException) as ctx:
            self.page(status="Banana")
        self.assertEqual(ctx.exception.status_code, 422)

    def test_department_and_branch_filters(self):
        emp = self.emps[0]
        if emp.department_id is not None:
            got = self.ids(department_id=emp.department_id)
            self.assertIn(self.a, got)
            for e in self.db.scalars(select(models.Employee).where(models.Employee.id.in_(got))):
                self.assertEqual(e.department_id, emp.department_id)
        self.assertEqual(self.ids(department_id=uuid.uuid4()), [])
        self.assertEqual(self.ids(branch_id=uuid.uuid4()), [])
        if emp.branch_id is not None:
            self.assertIn(self.a, self.ids(branch_id=emp.branch_id))

    def test_filters_combine_with_paging_sorting_and_each_other(self):
        emp = self.emps[0]
        p1 = self.page(limit=1, status="On Time", q=emp.employee_code)
        self.assertEqual([i["employee_id"] for i in p1["items"]], [self.a])
        self.assertFalse(p1["has_more"])
        # Sorted path (offset cursor) honours the same filters.
        self.assertEqual(self.ids(status="Late Check-In", sort_by="employee_name", sort_dir="asc"), [self.b])
        self.assertEqual(self.ids(q=emp.employee_code, status="Late Check-In"), [])
        # Paging a filtered list keeps the filter on every page.
        seen, cursor = [], None
        for _ in range(10):
            p = self.page(limit=1, cursor=cursor, status="On Time")
            seen += [i["employee_id"] for i in p["items"]]
            if not p["has_more"]:
                break
            cursor = p["next_cursor"]
        self.assertEqual(seen, [self.a])

    def test_scope_is_never_widened(self):
        # A plain employee only ever sees their own row, whatever q says.
        other = self.emps[0] if self.emps[0].id != self.emp.id else self.emps[1]
        rows = self.page(user=self.emp_user, q=other.employee_code, from_date=None, to_date=None)["items"]
        self.assertTrue(all(i["employee_id"] == self.emp.id for i in rows))

    # -- leave --
    def _leave(self, emp_id, lt, frm, to, status="approved"):
        lr = models.LeaveRequest(id=uuid.uuid4(), company_id=self.company_id, employee_id=emp_id,
                                 leave_type_id=lt.id, from_date=frm, to_date=to,
                                 days=(to - frm).days + 1, status=status)
        self.db.add(lr)
        self.db.flush()
        return lr

    def leaves(self, **kw):
        for k, v in dict(status=None, limit=500, offset=0, employee_id=None, open_only=False, history=False,
                         ends_on_or_after=None, cursor=None, response=None, id=None).items():
            kw.setdefault(k, v)
        return leave_api.list_leave_requests(db=self.db, current_user=self.owner, **kw)

    def test_leave_requests_q_type_and_overlap(self):
        types = list(self.db.scalars(select(models.LeaveType).where(
            models.LeaveType.company_id == self.company_id).limit(2)).all())
        if not types:
            self.skipTest("no leave type")
        lt = types[0]
        frm = self.today - 500 * DAY
        lr = self._leave(self.a, lt, frm, frm + 2 * DAY)
        mine = lambda rows: [r.id for r in rows if r.id == lr.id]  # noqa: E731
        code = self.emps[0].employee_code
        self.assertEqual(mine(self.leaves(q=code, from_date=frm, to_date=frm)), [lr.id])
        self.assertEqual(mine(self.leaves(q=code, leave_type_id=lt.id)), [lr.id])
        if len(types) > 1:
            self.assertEqual(mine(self.leaves(q=code, leave_type_id=types[1].id)), [])
        # Overlap: a window that only touches the last day matches, one a day later does not.
        self.assertEqual(mine(self.leaves(q=code, from_date=frm + 2 * DAY, to_date=frm + 5 * DAY)), [lr.id])
        self.assertEqual(mine(self.leaves(q=code, from_date=frm + 3 * DAY, to_date=frm + 5 * DAY)), [])
        self.assertEqual(mine(self.leaves(q=code, to_date=frm - DAY)), [])
        self.assertEqual(self.leaves(q="%"), [])
        for r in self.leaves(q=code, limit=100):
            self.assertEqual(r.employee_id, self.a)

    def test_leave_balances_q_and_leave_type(self):
        base = dict(limit=500, offset=0, employee_id=None)
        full = leave_api.list_leave_balances(db=self.db, current_user=self.owner, **base)
        if not full:
            self.skipTest("no balances")
        row = full[0]
        emp = self.db.get(models.Employee, row.employee_id)
        got = leave_api.list_leave_balances(db=self.db, current_user=self.owner, q=emp.employee_code, **base)
        self.assertTrue(got and all(g.employee_id == emp.id for g in got))
        got = leave_api.list_leave_balances(db=self.db, current_user=self.owner, q=emp.employee_code,
                                            leave_type=row.leave_type_name.lower(), **base)
        self.assertIn(row.id, [g.id for g in got])
        self.assertTrue(all(row.leave_type_name.lower() in g.leave_type_name.lower() for g in got))
        self.assertEqual(leave_api.list_leave_balances(db=self.db, current_user=self.owner, q="%", **base), [])
        self.assertEqual(leave_api.list_leave_balances(db=self.db, current_user=self.owner,
                                                       leave_type="zzz-none", **base), [])

    # -- regularizations / overtime (crud level: the routers pass these straight through) --
    def test_regularizations_q_and_range(self):
        reg = crud.create_regularization(self.db, self.a, self.day, "forgot", None, None)
        code = self.emps[0].employee_code
        get = lambda **k: [r.id for r in crud.list_regularizations(  # noqa: E731
            self.db, self.company_id, limit=500, **k)]
        self.assertIn(reg.id, get(search=code, from_date=self.day, to_date=self.day))
        self.assertNotIn(reg.id, get(search=code, from_date=self.day + DAY))
        self.assertNotIn(reg.id, get(search=code, to_date=self.day - DAY))
        self.assertNotIn(reg.id, get(search=self.emps[1].employee_code))
        self.assertEqual(get(search="%"), [])

    def test_overtime_q_and_range(self):
        ot = models.OvertimeRequest(id=uuid.uuid4(), employee_id=self.a, work_date=self.day, hours=2,
                                    status="pending", created_at=crud.utcnow() if hasattr(crud, "utcnow")
                                    else self.local(self.day, 12))
        self.db.add(ot)
        self.db.flush()
        code = self.emps[0].employee_code
        get = lambda **k: [r.id for r in crud.list_overtime_requests(  # noqa: E731
            self.db, self.company_id, limit=500, **k)]
        self.assertIn(ot.id, get(search=code, from_date=self.day, to_date=self.day))
        self.assertNotIn(ot.id, get(search=code, from_date=self.day + DAY))
        self.assertNotIn(ot.id, get(search=self.emps[1].employee_code))
        self.assertEqual(get(search="_"), [])

    def test_routers_expose_the_new_params(self):
        import inspect
        for fn, names in (
            (att_api.list_attendance_records, ("q", "status", "department_id", "branch_id")),
            (att_api.list_regularizations, ("q", "from_date", "to_date")),
            (leave_api.list_leave_requests, ("q", "leave_type_id", "from_date", "to_date")),
            (leave_api.list_leave_balances, ("q", "leave_type")),
            (work_api.list_overtime_requests, ("q", "from_date", "to_date")),
        ):
            params = inspect.signature(fn).parameters
            for n in names:
                self.assertIn(n, params, f"{fn.__name__} lacks {n}")
                self.assertIsNone(params[n].default)  # plain default: direct callers unaffected


if __name__ == "__main__":
    import unittest
    unittest.main()
