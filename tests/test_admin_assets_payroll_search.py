"""Server-side search / filter params on the Admin, Assets and Payroll lists:
audit-logs, users, asset-assignments (+ returns), asset-recovery-deductions,
reimbursements, loans, tax-declarations, payroll runs and salary structures.

Real dev DB (tenant acme) inside a transaction that is always rolled back,
far-future periods (2031) -- same base as tests.test_qa_payroll.

    cd backend && venv/Scripts/python -m pytest tests/test_admin_assets_payroll_search.py -q
"""

from __future__ import annotations

import datetime
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select  # noqa: E402

from app import crud, models  # noqa: E402
from tests.test_qa_payroll import PayrollQABase  # noqa: E402

D = datetime.date


class SearchParamsTests(PayrollQABase):
    def setUp(self):
        super().setUp()
        self.emp = self.emps[0]
        self.code = self.emp.employee_code
        self.as_("owner")

    def _get(self, path, **params):
        r = self.client.get(path, params=params)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_escape_like_helpers(self):
        self.assertIsNone(crud.search_pattern("  "))
        self.assertEqual(crud.search_pattern("50%_x"), "%50\\%\\_x%")

    # ── Admin ──
    def test_audit_logs_q(self):
        marker = "zqsearchprobe"
        crud.create_audit_log(self.db, self.cid, self.owner.id, "soft_delete", marker)
        base = self._get("/api/audit-logs")
        hit = self._get("/api/audit-logs", q=marker.upper())
        self.assertTrue(hit and all(marker in r["entity"].lower() for r in hit))
        self.assertLessEqual(len(hit), len(base) or len(hit))
        # Action is matched by its displayed spelling too, wildcards are literal.
        self.assertTrue(self._get("/api/audit-logs", q="soft delete"))
        self.assertEqual(self._get("/api/audit-logs", q="zq%probe"), [])
        self.assertEqual(self._get("/api/audit-logs", q="zq_searchprobe"), [])
        # Actor (email) match and the date filter still compose.
        self.assertTrue(self._get("/api/audit-logs", q=self.owner.email[:8]))
        today = datetime.date.today().isoformat()
        self.assertTrue(self._get("/api/audit-logs", q=marker, from_date=today, to_date=today))

    def test_users_q_role_active(self):
        everyone = self._get("/api/users", limit=500)
        self.assertTrue(everyone)
        hit = self._get("/api/users", q=self.owner.email.upper(), limit=500)
        self.assertIn(self.owner.email, {u["email"] for u in hit})
        self.assertLessEqual(len(hit), len(everyone))
        self.assertEqual(self._get("/api/users", q="%"), [])
        role = crud.get_user_primary_role(self.db, self.owner.id)
        by_role = self._get("/api/users", role=role.name.lower(), limit=500)
        self.assertIn(self.owner.email, {u["email"] for u in by_role})
        active = self._get("/api/users", active="true", limit=500)
        inactive = self._get("/api/users", active="false", limit=500)
        self.assertEqual(len(active) + len(inactive), len(everyone))
        self.assertTrue(all(u["status"] == "active" for u in active))

    # ── Assets ──
    def _assignment(self, tag, name, returned=False):
        item = crud.create_asset_inventory_item(
            self.db, self.cid, tag, "Laptop", "ZQ Model", "assigned", None, None, asset_name=name)
        a = crud.create_asset_assignment(self.db, item.id, self.emp.id, D(2031, 1, 5))
        if returned:
            a.returned_on = D(2031, 2, 1)
        self.db.flush()
        return item, a

    def test_asset_assignments_and_returns(self):
        _, active = self._assignment("ZQ-AST-1", "Zq Probe Book")
        _, back = self._assignment("ZQ-AST-2", "Zq Other Thing", returned=True)
        ids = lambda rows: {r["id"] for r in rows}
        by_tag = self._get("/api/asset-assignments", q="zq-ast-1")
        self.assertEqual(ids(by_tag), {str(active.id)})
        self.assertEqual(ids(self._get("/api/asset-assignments", q="other thing")), {str(back.id)})
        self.assertIn(str(active.id), ids(self._get("/api/asset-assignments", q=self.code)))
        self.assertEqual(self._get("/api/asset-assignments", q="zq-ast_"), [])
        self.assertEqual(ids(self._get("/api/asset-assignments", q="zq-ast", status="returned")), {str(back.id)})
        self.assertEqual(ids(self._get("/api/asset-assignments", q="zq-ast", status="active")), {str(active.id)})
        # The returns log (returned=true) takes q too.
        self.assertEqual(ids(self._get("/api/asset-assignments", returned="true", q="zq-ast")), {str(back.id)})

    def test_asset_recovery_deductions(self):
        item, a = self._assignment("ZQ-AST-3", "Zq Deduct", returned=True)
        d = crud.create_asset_recovery_deduction(self.db, self.cid, self.emp.id, a.id, 100, "lost", 1, 2031,
                                                 self.owner.id)
        self.db.flush()
        path = "/api/asset-recovery-deductions"
        ids = lambda rows: {r["id"] for r in rows}
        self.assertIn(str(d.id), ids(self._get(path, q="ZQ-AST-3")))
        self.assertIn(str(d.id), ids(self._get(path, q=self.code)))
        self.assertIn(str(d.id), ids(self._get(path, q="zq deduct", status="pending")))
        self.assertNotIn(str(d.id), ids(self._get(path, q="zq deduct", status="approved")))
        self.assertEqual(self._get(path, q="zq%deduct"), [])

    # ── Payroll ──
    def test_loans_tax_reimbursements(self):
        loan = crud.create_loan(self.db, self.emp.id, "Personal", 1000, 100, 900, self.cid)
        decl = crud.create_tax_declaration(self.db, self.emp.id, "2031-2032", "new", 0, 0)
        claim = crud.create_reimbursement(self.db, self.cid, self.emp.id, "ZQ travel", 50, D(2031, 3, 3))
        self.db.flush()
        loans = self._get("/api/loans", q=self.code.lower())
        self.assertIn(str(loan.id), {r["id"] for r in loans})
        self.assertEqual(self._get("/api/loans", q=self.code, status="closed-zz"), [])
        self.assertIn(str(loan.id), {r["id"] for r in self._get("/api/loans", q=self.code, status=loan.status)})
        self.assertEqual(self._get("/api/loans", q="zzz-no-such-employee"), [])
        decls = self._get("/api/tax-declarations", q=self.code, status=decl.status)
        self.assertIn(str(decl.id), {r["id"] for r in decls})
        self.assertEqual(self._get("/api/tax-declarations", q="%"), [])
        claims = self._get("/api/reimbursements", q=self.code, status=claim.status)
        self.assertIn(str(claim.id), {r["id"] for r in claims})
        self.assertEqual(self._get("/api/reimbursements", q=self.code, status="rejected-zz"), [])
        # Narrowing composes with keyset paging and never exceeds the plain list.
        r = self.client.get("/api/reimbursements", params={"q": self.code, "limit": 1})
        self.assertEqual(r.status_code, 200)
        self.assertLessEqual(len(r.json()), 1)

    def test_payroll_runs_year_status(self):
        run = self._run(4, 2031)
        self.db.flush()
        rows = self._get("/api/payroll/runs", year=2031)
        self.assertIn(str(run.id), {r["id"] for r in rows})
        self.assertTrue(all(r["period_year"] == 2031 for r in rows))
        self.assertEqual(self._get("/api/payroll/runs", year=2031, status="paid"), [])
        drafts = self._get("/api/payroll/runs", year=2031, status=run.status)
        self.assertIn(str(run.id), {r["id"] for r in drafts})

    def test_salary_structures_q_active(self):
        s = crud.create_salary_structure(self.db, self.cid, "ZQ_Find Me", D(2020, 1, 1), [
            {"component_id": self.basic.id, "percent_of": "ctc", "percent": 50},
            {"component_id": self.spl.id, "percent_of": "balance"}])
        self.db.flush()
        path = "/api/payroll/salary-structures"
        self.assertEqual({r["id"] for r in self._get(path, q="zq_find")}, {str(s.id)})
        self.assertEqual(self._get(path, q="zq%find"), [])
        self.assertIn(str(s.id), {r["id"] for r in self._get(path, q="find me", is_active="true")})
        self.assertEqual(self._get(path, q="find me", is_active="false"), [])
