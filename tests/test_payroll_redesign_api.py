"""Payroll redesign (pay-run workspace) endpoints: readiness, generate
skipped list, run summary / register / compare, submit / send back /
publish, activity, holds, bank file, statutory, structure and assignment
previews + bulk assign, self-service visibility + My Pay, template gallery
and preview.

Real dev DB (tenant acme) inside a transaction that is always rolled back,
far-future periods (2031) -- same base as tests.test_qa_payroll.

    cd backend && venv/Scripts/python -m unittest tests.test_payroll_redesign_api -v
"""

from __future__ import annotations

import datetime
import sys
import unittest
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select  # noqa: E402

from app import crud, models, payroll_period, payroll_workspace  # noqa: E402
from tests.test_qa_payroll import PayrollQABase  # noqa: E402

D = datetime.date


class RedesignBase(PayrollQABase):
    def setUp(self):
        super().setUp()
        for i, e in enumerate(self.emps):
            e.bank_account_no, e.bank_ifsc, e.bank_name = f"5010000{i:04d}", "HDFC0000123", "HDFC Bank"
        self.db.flush()

    def _close_run(self, run):
        payroll_period.approve_run(self.db, run, self.payroll_user)
        payroll_period.lock_run(self.db, run, self.payroll_user)
        self.db.flush()

    def _ids(self, rows):
        return {r["employee"]["id"] for r in rows}


class ReadinessAndGenerateTests(RedesignBase):
    def test_readiness_checks(self):
        e0, e1, e2, e3 = self.emps[:4]
        self._assign(e0)
        e2.date_of_joining = D(2031, 2, 5)
        self._assign(e2, from_date=D(2031, 2, 5))
        self._assign(e3)
        e3.bank_account_no = None
        e0.date_of_joining = D(2031, 1, 12)
        self.db.flush()
        self.as_("owner")
        with mock.patch.object(payroll_workspace, "MAX_LISTED", 100_000):
            r = self.client.get("/api/payroll/readiness", params={"year": 2031, "month": 1})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        checks = {c["key"]: c for c in body["checks"]}
        self.assertEqual(body["period"]["from_date"], "2031-01-01")
        self.assertEqual(body["period"]["pay_day"], "2031-01-31")
        # Some people are paid, so the ones without a salary are a warning: they
        # are listed and left out, they do not stop the run.
        self.assertEqual(checks["salary_assignment"]["level"], "warning")
        unassigned = {x["id"] for x in checks["salary_assignment"]["employees"]}
        self.assertIn(str(e1.id), unassigned)
        self.assertNotIn(str(e0.id), unassigned)
        self.assertIn(str(e2.id), {x["id"] for x in checks["joins_after_period"]["employees"]})
        self.assertIn(str(e3.id), {x["id"] for x in checks["bank_accounts"]["employees"]})
        self.assertEqual(checks["bank_accounts"]["level"], "warning")
        joiner = next(x for x in checks["new_joiners"]["employees"] if x["id"] == str(e0.id))
        self.assertLess(joiner["paid_days"], joiner["working_days"])
        self.assertIn("previous_run", checks)
        self.assertIn("statutory_settings", checks)
        self.assertEqual(body["can_start"], body["blockers"] == 0)
        # Self-service role: no access.
        self.as_("employee")
        self.assertEqual(self.client.get("/api/payroll/readiness", params={"year": 2031, "month": 1}).status_code,
                         403)

    def test_nobody_with_a_salary_blocks_the_run(self):
        self.as_("owner")
        with mock.patch.object(payroll_workspace, "MAX_LISTED", 100_000):
            r = self.client.get("/api/payroll/readiness", params={"year": 2033, "month": 1})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        checks = {c["key"]: c for c in body["checks"]}
        self.assertEqual(checks["salary_assignment"]["level"], "blocker")
        self.assertFalse(body["can_start"])

    def test_readiness_flags_structures_without_pf_or_esi(self):
        e0, e1 = self.emps[:2]
        self._assign(e0)  # QA Std has a PF line
        bare = crud.create_salary_structure(self.db, self.cid, "QA No PF", D(2020, 1, 1), [
            {"component_id": self.basic.id, "percent_of": "ctc", "percent": 50},
            {"component_id": self.spl.id, "percent_of": "balance"},
        ])
        self._assign(e1, structure=bare)
        self.db.flush()
        self.as_("owner")
        r = self.client.get("/api/payroll/readiness", params={"year": 2031, "month": 1})
        self.assertEqual(r.status_code, 200, r.text)
        checks = {c["key"]: c for c in r.json()["checks"]}
        flagged = {x["id"] for x in checks["no_statutory_deduction"]["employees"]}
        self.assertEqual(checks["no_statutory_deduction"]["level"], "warning")
        self.assertIn(str(e1.id), flagged)
        self.assertNotIn(str(e0.id), flagged)
        # A warning only: it must not stop the run from starting.
        self.assertNotEqual(checks["no_statutory_deduction"]["level"], "blocker")

    def test_company_without_pf_or_esi_is_never_blocked_or_warned(self):
        """A company not registered for PF / ESI: nobody's structure has the
        lines. Readiness stays startable, only an info line, and the run
        takes no PF / ESI (other real deductions such as loan EMIs still apply)."""
        e0, e1 = self.emps[:2]
        bare = crud.create_salary_structure(self.db, self.cid, "QA No PF Co", D(2020, 1, 1), [
            {"component_id": self.basic.id, "percent_of": "ctc", "percent": 50},
            {"component_id": self.spl.id, "percent_of": "balance"},
        ])
        self._assign(e0, structure=bare)
        self._assign(e1, structure=bare)
        self.db.flush()
        self.as_("owner")
        r = self.client.get("/api/payroll/readiness", params={"year": 2031, "month": 1})
        self.assertEqual(r.status_code, 200, r.text)
        checks = {c["key"]: c for c in r.json()["checks"]}
        self.assertEqual(checks["no_statutory_deduction"]["level"], "info")
        self.assertNotEqual(checks["statutory_settings"]["level"], "blocker")
        run = self._run(1)
        slips = self._generate(run)
        for slip in slips:
            if slip.employee_id in (e0.id, e1.id):
                codes = set(self._lines(slip))
                self.assertFalse({"QAPF", "PF", "EPF", "ESI", "ESIC"} & codes, codes)
                self.assertAlmostEqual(float(slip.net_pay),
                                       float(slip.gross_pay) - float(slip.total_deductions), places=2)

    def test_current_salaries_lists_latest_started_assignment(self):
        e0, e1 = self.emps[:2]
        self._assign(e0, ctc=480_000, from_date=D(2020, 2, 1))
        self._assign(e0, ctc=720_000, from_date=D(2021, 6, 1))        # a later revision: the current one
        self._assign(e1, ctc=900_000, from_date=D(2099, 1, 1))        # not started yet: not current
        self.db.flush()
        self.as_("owner")
        r = self.client.get("/api/payroll/salary-structure-assignments/current")
        self.assertEqual(r.status_code, 200, r.text)
        items = {x["employee_id"]: x for x in r.json()["items"]}
        self.assertEqual(items[str(e0.id)]["annual_ctc"], 720000.0)
        self.assertEqual(items[str(e0.id)]["from_date"], "2021-06-01")
        self.assertEqual(items[str(e0.id)]["structure_name"], "QA Std")
        self.assertNotIn(str(e1.id), items)
        self.as_("employee")
        self.assertEqual(self.client.get("/api/payroll/salary-structure-assignments/current").status_code, 403)

    def test_pay_run_waiting_for_approval_shows_in_the_approvals_inbox(self):
        """The approver was only notified; the Approvals page never listed the
        run. It must, for the approver and the preparer, with can_decide only
        for the approver."""
        self._assign(self.emps[0])
        run = self._run(1)
        self.as_("owner")
        self.assertEqual(self.client.post(f"/api/payroll/runs/{run.id}/generate").status_code, 200)

        def listed(role):
            self.as_(role)
            r = self.client.get("/api/approvals/inbox-sources")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertNotIn("payroll_runs", r.json()["errors"])
            return {x["id"]: x for x in (r.json()["sources"].get("payroll_runs") or [])}

        # Generated but not yet sent: not an approval request.
        self.assertNotIn(str(run.id), listed("payroll"))
        self.as_("owner")
        r = self.client.post(f"/api/payroll/runs/{run.id}/submit",
                             json={"note": "ok", "approver_user_id": str(self.payroll_user.id)})
        self.assertEqual(r.status_code, 200, r.text)
        approver_row = listed("payroll")[str(run.id)]
        self.assertTrue(approver_row["can_decide"])
        self.assertEqual(approver_row["status"], "pending")
        self.assertTrue(approver_row["period_label"])
        preparer_row = listed("owner")[str(run.id)]
        self.assertFalse(preparer_row["can_decide"])     # two-person rule: the preparer waits
        # Someone with no part in payroll sees nothing of it.
        self.assertNotIn(str(run.id), listed("employee"))

    def test_generate_returns_skipped_with_reasons(self):
        e0, e1, e2 = self.emps[:3]
        self._assign(e0)
        e1.date_of_joining = D(2031, 2, 5)
        self._assign(e1, from_date=D(2031, 2, 5))
        run = self._run(1)
        self.as_("owner")
        r = self.client.post(f"/api/payroll/runs/{run.id}/generate")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertGreaterEqual(body["slips_generated"], 1)
        self.assertIn("flagged_slips", body)
        reasons = {s["employee_id"]: s["reason"] for s in body["skipped"]}
        self.assertEqual(reasons.get(str(e1.id)), "joins_after_period")
        self.assertEqual(reasons.get(str(e2.id)), "no_assignment")
        self.assertEqual(body["skipped_count"], len(body["skipped"]))
        self.assertFalse(body["approval_voided"])
        self.assertEqual(body["run"]["review_state"], "in_review")
        self.assertFalse(body["run"]["can_approve"])  # the maker
        self.assertIn("another payroll user", body["run"]["approve_blocked_reason"])


class RunWorkspaceTests(RedesignBase):
    def _two_months(self):
        e0, e1, e2 = self.emps[:3]
        self._assign(e0, 600_000)
        self._assign(e1, 600_000)
        jan = self._run(1)
        self._generate(jan)
        self._close_run(jan)
        self._assign(e0, 720_000, from_date=D(2031, 2, 1))  # revision
        e2.date_of_joining = D(2031, 2, 10)
        self._assign(e2, 480_000, from_date=D(2031, 2, 10))  # new joiner
        feb = self._run(2)
        self._generate(feb)
        return jan, feb

    def test_summary_register_compare(self):
        e0, e1, e2 = self.emps[:3]
        jan, feb = self._two_months()
        self.as_("owner")
        r = self.client.get(f"/api/payroll/runs/{feb.id}/summary")
        self.assertEqual(r.status_code, 200, r.text)
        s = r.json()
        self.assertEqual(s["previous"]["run_id"], str(jan.id))
        bridge = {b["key"]: b for b in s["bridge"]}
        steps = sum(b["amount"] for k, b in bridge.items() if k != "current_net")
        self.assertAlmostEqual(steps, bridge["current_net"]["amount"], places=1)
        self.assertAlmostEqual(bridge["current_net"]["amount"], s["totals"]["net"], places=1)
        self.assertGreaterEqual(bridge["new_joiners"]["count"], 1)
        self.assertGreater(bridge["revisions_arrears"]["amount"], 0)
        self.assertIsNotNone(s["change_pct"]["net"])
        self.assertGreaterEqual(s["counts"]["new_joiners"], 1)

        r = self.client.get(f"/api/payroll/runs/{feb.id}/register", params={"filter": "new"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn(str(e2.id), self._ids(r.json()["items"]))
        r = self.client.get(f"/api/payroll/runs/{feb.id}/register", params={"filter": "changed"})
        rows = {x["employee"]["id"]: x for x in r.json()["items"]}
        self.assertIn(str(e0.id), rows)
        jan_net, feb_net = float(self._slip(jan, e0).net_pay), float(self._slip(feb, e0).net_pay)
        self.assertAlmostEqual(rows[str(e0.id)]["change_pct"], round((feb_net - jan_net) / jan_net * 100, 1),
                               delta=0.05)
        self.assertGreater(rows[str(e0.id)]["change_pct"], 5)
        self.assertIn("revision", {x["code"] for x in rows[str(e0.id)]["reasons"]})
        counts = r.json()["counts"]
        self.assertTrue({"all", "attention", "changed", "new", "held", "excluded"} <= set(counts))
        # Keyset paging walks every row exactly once.
        seen, cursor = [], None
        for _ in range(1000):
            params = {"limit": 7} | ({"cursor": cursor} if cursor else {})
            page = self.client.get(f"/api/payroll/runs/{feb.id}/register", params=params).json()
            seen += [x["employee"]["id"] for x in page["items"]]
            cursor = page["next_cursor"]
            if not cursor:
                break
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(len(seen), counts["all"])
        r = self.client.get(f"/api/payroll/runs/{feb.id}/register", params={"q": e0.first_name})
        self.assertIn(str(e0.id), self._ids(r.json()["items"]))

        slip = self._slip(feb, e0)
        r = self.client.get(f"/api/payroll/payslips/{slip.id}/compare")
        self.assertEqual(r.status_code, 200, r.text)
        c = r.json()
        self.assertEqual(c["previous_slip_id"], str(self._slip(jan, e0).id))
        self.assertIn("up", c["why"])
        self.assertIn("revised", c["why"])
        basic = next(x for x in c["lines"] if x["code"] == "QABASIC")
        self.assertAlmostEqual(basic["change"], 5_000, delta=1)

        r = self.client.get(f"/api/payroll/runs/{feb.id}/register/export", params={"format": "xlsx"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.content[:2] == b"PK")
        r = self.client.get(f"/api/payroll/runs/{feb.id}/register/export", params={"format": "csv"})
        self.assertIn("QA Basic (earning)", r.content.decode("utf-8-sig").splitlines()[0])

    def test_hold_release_and_activity(self):
        jan, feb = self._two_months()
        e1 = self.emps[1]
        slip = self._slip(feb, e1)
        self.as_("owner")
        self.assertEqual(self.client.post(f"/api/payroll/payslips/{slip.id}/hold", json={"reason": ""}).status_code,
                         422)
        r = self.client.post(f"/api/payroll/payslips/{slip.id}/hold", json={"reason": "Bank details pending"})
        self.assertEqual(r.status_code, 201, r.text)
        self.assertTrue(r.json()["active"])
        self.assertEqual(self.client.post(f"/api/payroll/payslips/{slip.id}/hold",
                                          json={"reason": "again"}).status_code, 409)
        held = self.client.get(f"/api/payroll/runs/{feb.id}/register", params={"filter": "held"}).json()
        self.assertEqual(self._ids(held["items"]), {str(e1.id)})
        self.assertEqual(held["items"][0]["status"], "held")
        r = self.client.post(f"/api/payroll/payslips/{slip.id}/release", json={"note": "added"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["active"])
        self.assertEqual(self.client.post(f"/api/payroll/payslips/{slip.id}/release").status_code, 404)
        types = [e["type"] for e in self.client.get(f"/api/payroll/runs/{feb.id}/activity").json()]
        self.assertIn("generated", types)
        self.assertLess(types.index("held"), types.index("released"))
        # Another company's slip is invisible.
        self.assertEqual(self.client.post(f"/api/payroll/payslips/{uuid.uuid4()}/hold",
                                          json={"reason": "x"}).status_code, 404)

    def test_submit_send_back_approve_regenerate_publish_pay_and_file(self):
        e0, e1 = self.emps[:2]
        self._assign(e0)
        self._assign(e1)
        run = self._run(1)
        self.as_("owner")
        self.client.post(f"/api/payroll/runs/{run.id}/generate")
        approvers = self.client.get("/api/payroll/approvers", params={"run_id": str(run.id)}).json()
        self.assertNotIn(str(self.owner.id), {a["user_id"] for a in approvers})
        # The generator can't be named approver.
        r = self.client.post(f"/api/payroll/runs/{run.id}/submit", json={"approver_user_id": str(self.owner.id)})
        self.assertEqual(r.status_code, 422, r.text)
        r = self.client.post(f"/api/payroll/runs/{run.id}/submit",
                             json={"note": "Incentives checked", "approver_user_id": str(self.payroll_user.id)})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["review_state"], "pending_approval")
        self.assertEqual(r.json()["pending_approver_id"], str(self.payroll_user.id))
        self.assertTrue(self.db.scalar(select(models.Notification).where(
            models.Notification.user_id == self.payroll_user.id, models.Notification.entity_id == run.id)))
        self.as_("payroll")
        me = self.client.get(f"/api/payroll/runs/{run.id}").json()
        self.assertTrue(me["can_approve"])
        self.assertEqual(me["submit_note"], "Incentives checked")
        self.assertEqual(self.client.post(f"/api/payroll/runs/{run.id}/send-back",
                                          json={"comment": "  "}).status_code, 422)
        r = self.client.post(f"/api/payroll/runs/{run.id}/send-back", json={"comment": "Fix Rahul's LOP"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["review_state"], "sent_back")
        self.assertEqual(r.json()["send_back_comment"], "Fix Rahul's LOP")
        self.assertEqual(self.client.post(f"/api/payroll/runs/{run.id}/approve").status_code, 200)
        # Regenerating an approved run voids the approval, visibly.
        self.as_("owner")
        r = self.client.post(f"/api/payroll/runs/{run.id}/generate")
        self.assertTrue(r.json()["approval_voided"])
        self.assertIsNone(r.json()["run"]["approved_by"])
        types = [e["type"] for e in self.client.get(f"/api/payroll/runs/{run.id}/activity").json()]
        self.assertTrue({"submitted", "sent_back", "approved", "approval_reset"} <= set(types), types)
        self.as_("payroll")
        self.client.post(f"/api/payroll/runs/{run.id}/approve")
        runs = {x["id"]: x for x in self.client.get("/api/payroll/runs", params={"limit": 500}).json()}
        self.assertTrue(runs[str(run.id)]["can_lock"])
        self.assertGreaterEqual(runs[str(run.id)]["slip_count"], 2)
        # Bank file needs a locked run; publish needs the confirmation.
        self.assertEqual(self.client.get(f"/api/payroll/runs/{run.id}/bank-file").status_code, 409)
        self.assertEqual(self.client.post(f"/api/payroll/runs/{run.id}/publish", json={}).status_code, 422)
        e1.bank_account_no = None
        self.db.flush()
        r = self.client.post(f"/api/payroll/runs/{run.id}/publish", json={"confirm": True})
        self.assertEqual(r.status_code, 200, r.text)
        pub = r.json()
        self.assertEqual(pub["run"]["status"], "locked")
        self.assertIn(str(e1.id), {h["employee"]["id"] for h in pub["held"]})
        self.assertGreaterEqual(pub["auto_held"], 1)
        r = self.client.get(f"/api/payroll/runs/{run.id}/bank-file")
        self.assertEqual(r.status_code, 200, r.text)
        lines = r.text.splitlines()
        self.assertEqual(lines[0].split(",")[:5], ["Beneficiary Name", "Account Number", "IFSC", "Amount",
                                                   "Narration"])
        self.assertIn(e0.bank_account_no, r.text)
        self.assertGreaterEqual(int(r.headers["x-bank-file-held"]), 1)
        st = self.client.get(f"/api/payroll/runs/{run.id}/statutory").json()
        pf = next(i for i in st["items"] if i["kind"] == "pf")
        self.assertEqual(pf["due_date"], "2031-02-15")
        self.assertGreater(pf["amount"], 0)
        self.assertEqual(next(i for i in st["items"] if i["kind"] == "tds")["due_date"], "2031-02-07")
        r = self.client.post(f"/api/payroll/runs/{run.id}/statutory/pf", json={"reference": "ECR-123"})
        self.assertEqual(r.status_code, 200, r.text)
        pf = next(i for i in r.json()["items"] if i["kind"] == "pf")
        self.assertEqual((pf["status"], pf["reference"]), ("filed", "ECR-123"))
        self.assertEqual(self.client.post(f"/api/payroll/runs/{run.id}/statutory/xyz", json={}).status_code, 404)
        self.assertEqual(self.client.post(f"/api/payroll/runs/{run.id}/mark-paid").json()["status"], "paid")
        self.assertEqual(payroll_workspace.statutory_due_date("tds", 2031, 3), D(2031, 4, 30))


class SelfServiceTests(RedesignBase):
    def test_employee_sees_only_released_payslips_and_my_pay(self):
        from app import deps

        me_user = self.users["employee"]
        if me_user.company_id != self.cid or me_user.employee_id is None:
            # A self-service login in the payroll company.
            me_user = next((u for u in self.db.scalars(select(models.User).where(
                models.User.company_id == self.cid, models.User.status == "active",
                models.User.employee_id.is_not(None))).all()
                if deps.get_payroll_scope(u, self.db) == "self"), None)
            if me_user is None:
                self.skipTest("no self-service user in the payroll company")
            self.users["employee"] = me_user
        me = self.db.get(models.Employee, me_user.employee_id)
        me.date_of_joining, me.employment_type = D(2020, 1, 1), "full_time"
        self._assign(me, 600_000)
        run = self._run(1)
        self._generate(run)
        slip = self._slip(run, me)
        self.as_("employee")
        ids = {r["id"] for r in self.client.get("/api/payroll/payslips", params={"limit": 500}).json()}
        self.assertNotIn(str(slip.id), ids)
        self.assertEqual(self.client.get(f"/api/payroll/payslips/{slip.id}").status_code, 404)
        self.assertEqual(self.client.get(f"/api/payroll/payslips/{slip.id}/pdf").status_code, 404)
        self.assertEqual(self.client.get(f"/api/payroll/payslips/{slip.id}/compare").status_code, 404)
        self._close_run(run)
        rows = {r["id"]: r for r in self.client.get("/api/payroll/payslips", params={"limit": 500}).json()}
        self.assertIn(str(slip.id), rows)
        self.assertEqual(rows[str(slip.id)]["run_status"], "locked")
        self.assertEqual(self.client.get(f"/api/payroll/payslips/{slip.id}").status_code, 200)
        self.assertEqual(self.client.get(f"/api/payroll/payslips/{slip.id}/compare").status_code, 200)
        r = self.client.get("/api/payroll/my-pay", params={"fy": 2030})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["fy"]["label"], "2030-31")
        self.assertIn(str(slip.id), {p["slip_id"] for p in body["payslips"]})
        self.assertEqual(body["latest"]["slip_id"], str(slip.id))
        self.assertIn("why", body["latest"]["change"])
        self.assertAlmostEqual(body["ytd"]["gross"], sum(p["gross"] for p in body["payslips"]), places=1)
        self.assertIsNotNone(body["ctc"])
        self.assertAlmostEqual(body["ctc"]["annual_ctc"], 600_000, places=0)
        self.assertEqual(body["ctc"]["employee_pf"], round(min(25_000, self.pf_ceiling) * 0.12, 2))
        # Org-only endpoints stay closed to self-service.
        self.assertEqual(self.client.get(f"/api/payroll/runs/{run.id}/summary").status_code, 403)


class SetupPreviewTests(RedesignBase):
    def test_structure_preview_checks_and_copy(self):
        self.as_("owner")
        lines = [{"component_id": str(self.basic.id), "percent_of": "ctc", "percent": 50},
                 {"component_id": str(self.hra.id), "percent_of": "basic", "percent": 40},
                 {"component_id": str(self.spl.id), "percent_of": "balance"},
                 {"component_id": str(self.pf.id)}]
        r = self.client.post("/api/payroll/salary-structures/preview",
                             json={"lines": lines, "ctc_samples": [960_000, 2_000_000]})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["ok"])
        s = body["samples"][0]
        self.assertAlmostEqual(s["gross_monthly"], 80_000, places=0)
        self.assertAlmostEqual(s["deductions"]["employee_pf"], min(40_000, self.pf_ceiling) * 0.12, places=2)
        checks = {c["key"]: c for c in s["checks"]}
        self.assertTrue(checks["sums_to_ctc"]["ok"])
        self.assertTrue(checks["wage_rule_50"]["ok"])
        self.assertTrue(checks["pf_ceiling"]["ok"])
        self.assertAlmostEqual(s["take_home_monthly"], s["gross_monthly"] - s["deductions"]["total"], places=2)
        self.assertGreater(body["samples"][1]["tds_estimate_monthly"], 0)
        self.assertTrue(body["assumptions"])
        bad = [{"component_id": str(self.basic.id), "percent_of": "ctc", "percent": 30},
               {"component_id": str(self.spl.id), "percent_of": "ctc", "percent": 80}]
        r = self.client.post("/api/payroll/salary-structures/preview", json={"lines": bad})
        self.assertFalse(r.json()["ok"])
        checks = {c["key"]: c for c in r.json()["samples"][0]["checks"]}
        self.assertEqual(checks["percent_over_100"]["level"], "error")
        self.assertFalse(checks["wage_rule_50"]["ok"])
        self.assertEqual(self.client.post("/api/payroll/salary-structures/preview",
                                          json={"lines": [{"component_id": str(uuid.uuid4())}]}).status_code, 422)
        # Nothing was saved.
        self.assertIsNone(self.db.scalar(select(models.SalaryStructure).where(
            models.SalaryStructure.name == "QA Copy")))
        # Create from existing + suggested_for; list shows employee counts.
        dept = self.emps[0].department_id
        r = self.client.post("/api/payroll/salary-structures", json={
            "name": "QA Copy", "copy_from": str(self.structure.id),
            "suggested_for": {"department_id": str(dept) if dept else None}})
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(len(r.json()["lines"]), 4)
        self.assertEqual(self.client.post("/api/payroll/salary-structures", json={"name": "QA Empty"}).status_code,
                         422)
        self._assign(self.emps[0], from_date=D(2020, 1, 1))
        listed = {s["id"]: s for s in self.client.get("/api/payroll/salary-structures").json()}
        self.assertEqual(listed[str(self.structure.id)]["employee_count"], 1)

    def test_assignment_preview_bulk_and_arrears(self):
        e0, e1, e2, e3 = self.emps[:4]
        e3.employment_type, e3.contract_rate_unit, e3.contract_rate_amount = "Freelancer", "hourly", 500
        self.db.flush()
        self.as_("owner")
        rows = [{"employee_id": str(e0.id), "structure_id": str(self.structure.id), "annual_ctc": 600000,
                 "from_date": "2031-01-01"},
                {"employee_id": str(e1.id), "structure_id": str(self.structure.id), "from_date": "2031-01-01"},
                {"employee_id": str(e3.id), "annual_ctc": 300000},
                {"employee_id": str(uuid.uuid4()), "annual_ctc": 1}]
        r = self.client.post("/api/payroll/salary-structure-assignments/preview", json={"rows": rows})
        self.assertEqual(r.status_code, 200, r.text)
        out = r.json()["rows"]
        self.assertEqual([x["status"] for x in out], ["ready", "error", "not_needed", "error"])
        self.assertAlmostEqual(out[0]["gross_monthly"], 50_000, places=0)
        self.assertIsNotNone(out[0]["recommended_structure_id"])
        self.assertIn("CTC", out[1]["message"])
        self.assertEqual(self.db.scalar(select(models.SalaryStructureAssignment).where(
            models.SalaryStructureAssignment.employee_id == e0.id)), None)
        r = self.client.post("/api/payroll/salary-structure-assignments/bulk", json={"rows": rows})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["saved"], 1)
        self.assertEqual(body["rows"][0]["status"], "saved")
        self.assertEqual(body["rows"][2]["status"], "skipped")
        a = self.db.scalar(select(models.SalaryStructureAssignment).where(
            models.SalaryStructureAssignment.employee_id == e0.id))
        self.assertEqual(str(a.id), body["rows"][0]["assignment_id"])
        # Back-dated raise over a locked month -> arrears preview.
        jan = self._run(1)
        self._generate(jan)
        self._close_run(jan)
        r = self.client.post("/api/payroll/salary-structure-assignments/preview", json={"rows": [
            {"employee_id": str(e0.id), "structure_id": str(self.structure.id), "annual_ctc": 720000,
             "from_date": "2031-01-01"}]})
        row = r.json()["rows"][0]
        self.assertAlmostEqual(row["arrears_total"], 10_000, delta=50)
        self.assertEqual(row["current"]["annual_ctc"], 600_000)


class TemplateTests(RedesignBase):
    def test_gallery_and_preview_with_options(self):
        e0 = self.emps[0]
        self._assign(e0)
        run = self._run(1)
        self._generate(run)
        self.as_("owner")
        g = self.client.get("/api/payroll/payslip-templates/gallery")
        self.assertEqual(g.status_code, 200, g.text)
        layouts = g.json()["layouts"]
        self.assertTrue(layouts)
        self.assertIn("uan", {m["key"] for m in layouts[0]["form_v"]["missing"]})
        r = self.client.post("/api/payroll/payslip-templates/preview", json={
            "employee_id": str(e0.id), "slip_id": str(self._slip(run, e0).id), "layout_key": layouts[0]["key"],
            "options": {"show_ytd": False, "show_logo": False, "pan_password": True}})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["data_source"], "payslip")
        self.assertFalse(body["form_v"]["ok"])
        self.assertTrue(body["pdf_password"]["enabled"])
        self.assertIn("nth-child(3)", body["rendered_html"])
        html = "<div>{{company_name}} {{employee_name}} {{designation}} {{uan}} {{bank_account_no}} {{pay_period}}" \
               " {{paid_days}} <table>{{earnings_rows}}</table> {{gross_salary}} <table>{{deductions_rows}}</table>" \
               " {{net_salary}}</div>"
        r = self.client.post("/api/payroll/payslip-templates/preview", json={
            "employee_id": str(e0.id), "html_body": html, "options": {"show_employer_contributions": True}})
        self.assertTrue(r.json()["form_v"]["ok"], r.json()["form_v"])
        self.assertEqual(self.client.post("/api/payroll/payslip-templates/preview", json={
            "employee_id": str(e0.id), "layout_key": "nope"}).status_code, 404)
        self.as_("employee")
        self.assertEqual(self.client.get("/api/payroll/payslip-templates/gallery").status_code, 403)


class StatutorySettingsTests(RedesignBase):
    """Company statutory profile: PF / ESI / Professional Tax switches, the
    dated PF ceiling, and the optional review stage."""

    def _gen_lines(self, month=3):
        run = self._run(month)
        self._generate(run)
        return run, self._lines(self._slip(run, self.emps[0]))

    def test_settings_roundtrip_and_validation(self):
        self._assign(self.emps[0])
        self.as_("payroll")
        d = self.client.get("/api/payroll/statutory-settings").json()
        self.assertTrue(d["pf_enabled"])
        self.assertEqual(d["pf_ceiling_in_force"], d["pf_ceiling_government"])
        r = self.client.put("/api/payroll/statutory-settings", json={"pt_enabled": True})
        self.assertEqual(r.status_code, 422, r.text)  # needs a state
        r = self.client.put("/api/payroll/statutory-settings", json={"pt_state": "Narnia"})
        self.assertEqual(r.status_code, 422, r.text)
        r = self.client.put("/api/payroll/statutory-settings", json={"pt_enabled": True, "pt_state": "Karnataka"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["pt_state"], "Karnataka")
        r = self.client.post("/api/payroll/statutory-rules", json={
            "code": "ESI_WAGE_CEILING", "value": 30000, "effective_from": "2031-01-01", "note": "test"})
        self.assertEqual(r.status_code, 200, r.text)
        rid = r.json()["custom_rules"][0]["id"]
        self.assertEqual(self.client.post("/api/payroll/statutory-rules", json={
            "code": "PF_EMPLOYEE_RATE", "value": 12, "effective_from": "2031-01-01"}).status_code, 422)
        self.assertEqual(self.client.delete(f"/api/payroll/statutory-rules/{rid}").status_code, 200)
        self.as_("employee")
        self.assertEqual(self.client.put("/api/payroll/statutory-settings", json={"pf_enabled": False}).status_code, 403)

    def test_pf_off_and_company_ceiling(self):
        self._assign(self.emps[0], ctc=1_200_000)
        run, lines = self._gen_lines(3)
        self.assertAlmostEqual(lines["QAPF"], 3000.0, places=2)  # government ceiling 25,000 x 12%
        crud.upsert_company_settings(self.db, self.cid, {"pf_wage_ceiling": 15000})
        self._generate(run)
        self.assertAlmostEqual(self._lines(self._slip(run, self.emps[0]))["QAPF"], 1800.0, places=2)
        crud.upsert_company_settings(self.db, self.cid, {"pf_wage_ceiling": None, "pf_enabled": False})
        self._generate(run)
        self.assertNotIn("QAPF", self._lines(self._slip(run, self.emps[0])))

    def test_pt_by_state_is_a_line_only_when_on(self):
        self.emps[0].branch_id = None  # no branch: the company's PT state applies (a branch's own state wins)
        self.db.flush()
        self._assign(self.emps[0], ctc=1_200_000)
        run, lines = self._gen_lines(3)
        self.assertNotIn("PT", lines)
        crud.upsert_company_settings(self.db, self.cid, {"pt_enabled": True, "pt_state": "Karnataka"})
        self._generate(run)
        self.assertEqual(self._lines(self._slip(run, self.emps[0]))["PT"], 200.0)
        run2 = self._run(2)
        self._generate(run2)
        self.assertEqual(self._lines(self._slip(run2, self.emps[0]))["PT"], 300.0)  # February

    def test_review_required_gates_approve_and_lock(self):
        self._assign(self.emps[0])
        crud.upsert_company_settings(self.db, self.cid, {"payroll_review_required": True})
        run = self._run(4)
        self._generate(run)
        with self.assertRaises(payroll_period.PayrollStateError):
            payroll_period.approve_run(self.db, run, self.payroll_user)
        self.as_("owner")
        r = self.client.post(f"/api/payroll/runs/{run.id}/submit", json={})
        self.assertEqual(r.status_code, 200, r.text)
        self.db.expire_all()
        payroll_period.approve_run(self.db, run, self.payroll_user)
        with self.assertRaises(payroll_period.PayrollStateError):
            payroll_period.lock_run(self.db, run, self.owner)  # the preparer cannot finalise
        payroll_period.lock_run(self.db, run, self.payroll_user)
        self.assertEqual(run.status, "locked")

    def test_salary_set_up_after_a_locked_month_pays_that_month_as_arrears(self):
        """A person with no payslip in a locked run (salary assigned late) is
        owed that month: it is paid as arrears in the next run."""
        self._assign(self.emps[0])
        self.emps[1].date_of_joining = D(2030, 1, 1)
        self.db.flush()
        jan = self._run(1)
        self._generate(jan)
        self._close(jan)
        self.assertIsNone(self._slip(jan, self.emps[1]))  # no salary yet -> no slip
        self._assign(self.emps[1], from_date=D(2031, 1, 1))  # assigned after the lock
        self.db.flush()
        feb = self._run(2)
        self._generate(feb)
        lines = self._lines(self._slip(feb, self.emps[1]))
        self.assertIn("ARREARS", lines)
        self.assertGreater(lines["ARREARS"], 0)

    def test_readiness_works_with_loss_of_pay_deduction_on(self):
        self._assign(self.emps[0])
        crud.upsert_company_settings(self.db, self.cid, {"lop_deduction_enabled": True, "pf_enabled": True})
        self.db.flush()
        self.as_("owner")
        r = self.client.get("/api/payroll/readiness", params={"year": 2031, "month": 3})
        self.assertEqual(r.status_code, 200, r.text)

    def test_adding_bank_details_releases_the_automatic_hold(self):
        emp = self.emps[0]
        emp.bank_account_no = emp.bank_ifsc = None
        self._assign(emp)
        run = self._run(3)
        self._generate(run)
        self._close(run)
        slip = self._slip(run, emp)
        hold = payroll_workspace.hold_salary(self.db, self.owner.id, slip, run, "No bank account on file",
                                             source="auto_bank")
        manual = None
        self.assertIsNone(hold.released_at)
        emp.bank_account_no, emp.bank_ifsc = "123456789012", "HDFC0000123"
        crud.update_employee_profile(self.db, emp, {"bank_account_no": "123456789012"})
        self.db.refresh(hold)
        self.assertIsNotNone(hold.released_at)
        self.assertEqual(hold.release_note, "Bank details added")
        self.assertIsNone(manual)

    def test_held_salary_stays_unpaid_then_is_released_and_paid_late(self):
        a, b = self.emps[0], self.emps[1]
        for e in (a, b):
            e.bank_account_no, e.bank_ifsc, e.bank_name = "123456789012", "HDFC0000123", "HDFC"
            self._assign(e)
        self.db.flush()
        run = self._run(3)
        self._generate(run)
        self._close(run)
        held_slip = self._slip(run, b)
        payroll_workspace.hold_salary(self.db, self.owner.id, held_slip, run, "Verify account")
        payroll_period.mark_paid(self.db, run, self.payroll_user)
        self.db.flush()
        self.assertEqual(self._slip(run, a).status, "paid")
        self.assertNotEqual(held_slip.status, "paid")  # held: never in the bank file, so not paid
        self.assertEqual(payroll_workspace._late_payable_slips(self.db, run), [])  # still held
        hold = payroll_workspace.active_hold(self.db, held_slip.id)
        payroll_workspace.release_salary(self.db, self.owner.id, hold, run, "verified")  # allowed on a paid run
        late = payroll_workspace._late_payable_slips(self.db, run)
        self.assertEqual([s.id for s in late], [held_slip.id])
        csv_text, info = payroll_workspace.bank_file(self.db, run)
        self.assertEqual(info["rows"], 1)  # the paid one is not listed again
        self.assertIn(b.bank_account_no, csv_text)
        self.assertEqual(payroll_workspace.pay_released_salaries(self.db, run, self.owner.id), 1)
        self.assertEqual(held_slip.status, "paid")
        self.assertEqual(payroll_workspace._late_payable_slips(self.db, run), [])


if __name__ == "__main__":
    unittest.main()
