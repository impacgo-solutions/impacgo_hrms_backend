"""Default list order: newest created record first (created_at DESC) with a stable tie-breaker, in SQL, across pages.

    cd backend && venv/Scripts/python -m unittest tests.test_default_sort_order -v

Real functions/routes against the dev DB inside a transaction that is always rolled back.
"""

from __future__ import annotations

import datetime
import os
import sys
import unittest
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import crud, models  # noqa: E402
from tests.test_qa_employees_org import _QABase  # noqa: E402

NOW = datetime.datetime.now(datetime.timezone.utc)


def future(days: int) -> datetime.datetime:
    """A created_at later than anything already in the dev DB, so our rows must lead the list."""
    return NOW + datetime.timedelta(days=days)


class NewestFirstTests(_QABase):
    def walk(self, fetch, cursor_of, page=2):
        """Pages through a list with keyset cursors; returns every row in order (and checks no row repeats)."""
        out, cursor = [], None
        for _ in range(200):
            rows = fetch(page, cursor)
            out.extend(rows)
            if len(rows) < page:
                break
            cursor = cursor_of(rows[-1])
        ids = [r.id for r in out]
        self.assertEqual(len(ids), len(set(ids)), "a row was returned twice across pages")
        return out

    # ── assets: new first, then the old A-Z tag order for rows created together / before the column existed ──
    def test_assets_new_first_then_tag_order_and_paging(self):
        prefix = f"ZZSORT{uuid.uuid4().hex[:6].upper()}-"
        def asset(tag, created_at):
            a = models.AssetInventoryItem(id=uuid.uuid4(), company_id=self.company_id, asset_tag=prefix + tag,
                                          asset_type="Laptop", status="available", created_at=created_at)
            self.db.add(a)
            return a
        asset("L2", None); asset("L1", None)                    # created before the column existed
        asset("M2", future(5)); asset("M1", future(5))          # created together
        asset("N3", future(7)); asset("N1", future(6))
        self.db.flush()
        expected = [prefix + t for t in ("N3", "N1", "M1", "M2", "L1", "L2")]
        full = crud.list_asset_inventory(self.db, self.company_id, search=prefix)
        self.assertEqual([a.asset_tag for a in full], expected)
        paged = self.walk(lambda n, c: crud.list_asset_inventory(self.db, self.company_id, search=prefix, limit=n, cursor=c),
                          lambda a: crud.created_cursor(a, a.asset_tag))
        self.assertEqual([a.asset_tag for a in paged], expected)

    def test_a_newly_created_asset_is_first_in_the_unfiltered_list(self):
        r = self.client.post("/api/asset-inventory", json={"type": "Laptop", "category": "office"})
        self.assertEqual(r.status_code, 201, r.text)
        first = self.client.get("/api/asset-inventory?limit=5").json()[0]
        self.assertEqual(first["tag"], r.json()["tag"])

    # ── employees (People directory): newest hire first, A-Z within the same instant ──
    def test_people_directory_newest_hire_first_and_pages_match(self):
        a = self.new_employee(first_name="Zed", created_at=future(3))
        b = self.new_employee(first_name="Amy", created_at=future(2))
        c = self.new_employee(first_name="Bob", created_at=future(2))   # same instant as Amy -> A-Z
        full = crud.list_employees_full(self.db, self.company_id)
        ids = [r["id"] for r in full]
        self.assertEqual(ids[:3], [str(a.id), str(b.id), str(c.id)])
        pages, cursor = [], None
        for _ in range(100):
            page = crud.list_employees_full(self.db, self.company_id, limit=4, cursor=cursor)
            pages += [r["id"] for r in page["items"]]
            if not page["has_more"]:
                break
            cursor = page["next_cursor"]
        self.assertEqual(pages, ids, "paged directory differs from the full list")
        self.assertEqual(len(pages), len(set(pages)))

    # ── projects ──
    def test_projects_new_first_then_name(self):
        tag = uuid.uuid4().hex[:5]
        def project(name, created_at):
            p = models.Project(id=uuid.uuid4(), company_id=self.company_id, code=f"Z{tag}{name}", name=f"ZZ{tag} {name}", created_at=created_at)
            self.db.add(p)
        project("B", future(4)); project("A", future(4)); project("C", future(6))
        self.db.flush()
        full = crud.list_projects(self.db, self.company_id, search=f"ZZ{tag}")
        self.assertEqual([p.name for p in full], [f"ZZ{tag} C", f"ZZ{tag} A", f"ZZ{tag} B"])
        paged = self.walk(lambda n, c: crud.list_projects(self.db, self.company_id, search=f"ZZ{tag}", limit=n, cursor=c),
                          lambda p: crud.created_cursor(p, p.name))
        self.assertEqual([p.name for p in paged], [p.name for p in full])

    # ── lists that had no meaningful order (id ASC): newest first, old rows last ──
    def test_okrs_newest_first_old_rows_last_and_paging(self):
        def okr(title, created_at):
            o = models.CompanyOkr(id=uuid.uuid4(), company_id=self.company_id, level="company", title=title,
                                  owner_name="Owner", created_at=created_at)
            self.db.add(o)
            return o
        old = okr("ZZ old", None)
        n1, n2, n3 = okr("ZZ one", future(1)), okr("ZZ two", future(2)), okr("ZZ three", future(3))
        self.db.flush()
        full = crud.list_okrs(self.db, self.company_id, search="ZZ ")
        self.assertEqual([o.id for o in full], [n3.id, n2.id, n1.id, old.id])
        paged = self.walk(lambda n, c: crud.list_okrs(self.db, self.company_id, search="ZZ ", limit=n, cursor=c),
                          crud.created_cursor)
        self.assertEqual([o.id for o in paged], [o.id for o in full])

    def test_loans_newest_first(self):
        emp = self.template_emp
        ids = []
        for days in (1, 3, 2):
            loan = models.Loan(id=uuid.uuid4(), employee_id=emp.id, loan_type="Salary Advance", principal_amount=1000,
                               outstanding_balance=1000, created_at=future(days))
            self.db.add(loan)
            ids.append((days, loan.id))
        self.db.flush()
        rows = crud.list_loans(self.db, self.company_id, employee_id=emp.id)
        newest_three = [r.id for r in rows[:3]]
        self.assertEqual(newest_three, [i for _d, i in sorted(ids, reverse=True)])


    # ── date-based lists: a record created now is first even when its own date is old (back-dated);
    #    records created together, and rows from before created_at existed, keep the business-date order ──
    def _check(self, make_old, make_new, fetch, cursor_of, key):
        """make_old(n) -> row with created_at NULL; make_new(date, created_at) -> new row. Expects newest created first."""
        old_recent = make_old(datetime.date(2026, 4, 30))   # legacy row, later business date
        old_early = make_old(datetime.date(2026, 4, 2))     # legacy row, earlier business date
        back_dated = make_new(datetime.date(2026, 1, 5), future(20))   # created last, but dated long ago
        same_a = make_new(datetime.date(2026, 3, 1), future(10))        # created together ...
        same_b = make_new(datetime.date(2026, 3, 9), future(10))        # ... later date first
        self.db.flush()
        expected = [back_dated.id, same_b.id, same_a.id, old_recent.id, old_early.id]
        got = [r.id for r in fetch(None, None) if r.id in set(expected)]
        self.assertEqual(got, expected, key)
        paged = self.walk(lambda n, c: fetch(n, c), cursor_of)
        self.assertEqual([r.id for r in paged if r.id in set(expected)], expected, key + " (paged)")

    def test_leave_requests_new_first_even_when_back_dated(self):
        emp, lt = self.template_emp, self.db.scalar(__import__("sqlalchemy").select(models.LeaveType).where(models.LeaveType.company_id == self.company_id).limit(1))
        def mk(d, created_at):
            r = models.LeaveRequest(id=uuid.uuid4(), company_id=self.company_id, employee_id=emp.id, leave_type_id=lt.id,
                                    from_date=d, to_date=d, days=1, status="pending", created_at=created_at)
            self.db.add(r)
            return r
        self._check(lambda d: mk(d, None), mk,
                    lambda n, c: crud.list_leave_requests(self.db, self.company_id, employee_ids=[emp.id], limit=n, cursor=c),
                    lambda r: crud.created_cursor(r, r.from_date), "leave")

    def test_expense_claims_new_first_even_when_back_dated(self):
        emp = self.template_emp
        def mk(d, created_at):
            c = models.ExpenseClaim(id=uuid.uuid4(), company_id=self.company_id, claim_no=f"ZZ-{uuid.uuid4().hex[:8]}",
                                    employee_id=emp.id, claim_date=d, created_at=created_at)
            self.db.add(c)
            return c
        self._check(lambda d: mk(d, None), mk,
                    lambda n, c: crud.list_expense_claims(self.db, self.company_id, employee_ids=[emp.id], limit=n, cursor=c),
                    lambda r: crud.created_cursor(r, r.claim_date), "expense")

    def test_job_openings_new_first_even_when_back_dated(self):
        def mk(d, created_at):
            o = models.JobOpening(id=uuid.uuid4(), company_id=self.company_id, title="ZZ opening", posted_date=d, created_at=created_at)
            self.db.add(o)
            return o
        self._check(lambda d: mk(d, None), mk,
                    lambda n, c: [o for o in crud.list_job_openings(self.db, self.company_id, limit=n, cursor=c)],
                    lambda r: crud.created_cursor(r, r.posted_date), "openings")

    def test_documents_new_first_even_when_back_dated(self):
        emp = self.template_emp
        def mk(d, created_at):
            r = models.DocumentRecord(id=uuid.uuid4(), employee_id=emp.id, document_type="ZZ Policy", uploaded_on=d, created_at=created_at)
            self.db.add(r)
            return r
        self._check(lambda d: mk(d, None), mk,
                    lambda n, c: crud.list_document_records(self.db, self.company_id, employee_ids=[emp.id], limit=n, cursor=c, document_type="ZZ Policy"),
                    lambda r: crud.created_cursor(r, r.uploaded_on), "documents")

    # ── cursors ──
    def test_old_id_only_and_garbage_cursors_are_rejected_not_silently_restarted(self):
        for bad in (crud.encode_cursor("", uuid.uuid4()), "not-a-cursor", crud.encode_cursor("2026-13-45", uuid.uuid4())):
            with self.assertRaises(crud.InvalidCursor):
                crud.list_okrs(self.db, self.company_id, limit=5, cursor=bad)

    def test_endpoint_hands_out_a_working_next_cursor(self):
        for i in range(3):
            self.db.add(models.CompanyOkr(id=uuid.uuid4(), company_id=self.company_id, level="company", title=f"ZZ page {i}",
                                          owner_name="Owner", created_at=future(10 + i)))
        self.db.flush()
        r1 = self.client.get("/api/okrs?limit=2&q=ZZ page")
        self.assertEqual(r1.status_code, 200, r1.text)
        cursor = r1.headers.get("X-Next-Cursor")
        self.assertTrue(cursor)
        self.assertEqual([o["title"] for o in r1.json()], ["ZZ page 2", "ZZ page 1"])
        r2 = self.client.get(f"/api/okrs?limit=2&q=ZZ page&cursor={cursor}")
        self.assertEqual([o["title"] for o in r2.json()], ["ZZ page 0"])
        self.assertEqual(self.client.get("/api/okrs?cursor=garbage").status_code, 400)


if __name__ == "__main__":
    unittest.main()
