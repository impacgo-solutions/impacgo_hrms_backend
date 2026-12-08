"""Freelancer deactivation / re-activation: nothing is deleted, access is cut, history stays."""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import access_lifecycle, crud, models  # noqa: E402
from app.routers import freelancer_offboarding as api  # noqa: E402
from tests.test_freelancer_onboarding import FreelancerOnboardingTests  # noqa: E402


class FreelancerOffboardingTests(FreelancerOnboardingTests):
    def _deactivate(self, e, reason="work_completed", note=None):
        return api.deactivate_freelancer(e.id, api.DeactivateIn(reason=reason, note=note),
                                         db=self.db, current_user=self.owner)

    def test_deactivate_keeps_record_blocks_login_and_logs(self):
        e = self._create_freelancer()
        user = self.db.scalar(select(models.User).where(models.User.employee_id == e.id))
        out = self._deactivate(e, note="Project delivered")
        self.db.refresh(e)
        self.assertEqual((e.is_active, e.status, out["status"]), (False, "Inactive", "Inactive"))
        self.assertIsNotNone(self.db.get(models.Employee, e.id))  # never deleted
        self.assertTrue(access_lifecycle.employee_access_blocked(e))
        # Out of the regular directory, listed under inactive freelancers.
        self.assertNotIn(e.id, [x.id for x in crud.list_employees(self.db, self.cid)])
        listed = api.inactive_freelancers(q=e.employee_code, limit=50, offset=0, db=self.db, current_user=self.owner)
        self.assertEqual([r["employee_id"] for r in listed["items"]], [e.id])
        self.assertEqual(listed["items"][0]["reason"], "work_completed")
        hist = api.offboarding_history(e.id, db=self.db, current_user=self.owner)
        self.assertEqual([h["action"] for h in hist], ["deactivate"])
        self.assertIsNotNone(user)

    def test_reactivate_restores_and_history_keeps_both(self):
        e = self._create_freelancer()
        self._deactivate(e)
        api.reactivate_freelancer(e.id, api.ReactivateIn(note="New project"), db=self.db, current_user=self.owner)
        self.db.refresh(e)
        self.assertEqual((e.is_active, e.status), (True, "Active"))
        self.assertFalse(access_lifecycle.employee_access_blocked(e))
        self.assertIn(e.id, [x.id for x in crud.list_employees(self.db, self.cid)])
        hist = api.offboarding_history(e.id, db=self.db, current_user=self.owner)
        self.assertEqual(sorted(h["action"] for h in hist), ["deactivate", "reactivate"])
        self.assertEqual(api.inactive_freelancers(q=None, limit=50, offset=0, db=self.db,
                                                  current_user=self.owner)["items"], [])

    def test_guards(self):
        e = self._create_freelancer()
        self.assertEqual(self.code(self._deactivate, e, "bogus"), 422)
        self.assertEqual(self.code(self._deactivate, e, "other"), 422)  # note required
        self._deactivate(e)
        self.assertEqual(self.code(self._deactivate, e), 409)  # already inactive
        api.reactivate_freelancer(e.id, api.ReactivateIn(), db=self.db, current_user=self.owner)
        with self.assertRaises(HTTPException) as ctx:
            api.reactivate_freelancer(e.id, api.ReactivateIn(), db=self.db, current_user=self.owner)
        self.assertEqual(ctx.exception.status_code, 409)

    def test_regular_employee_is_refused(self):
        emp = self.db.scalar(select(models.Employee).where(
            models.Employee.company_id == self.cid, models.Employee.is_active.is_(True),
            models.Employee.employment_type.notin_(("Freelancer", "freelancer", "Freelance"))).limit(1))
        if emp is None:
            self.skipTest("no regular employee in fixture")
        self.assertEqual(self.code(self._deactivate, emp), 409)


if __name__ == "__main__":
    unittest.main()
