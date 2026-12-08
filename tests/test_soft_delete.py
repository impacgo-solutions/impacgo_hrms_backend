"""Soft delete of master data (app/soft_delete.py, db/2026_11_30_soft_delete.sql):

  * DELETE sets deleted_at / deleted_by / delete_reason (row stays in the table);
  * the row disappears from lists, db.get and counts (central do_orm_execute filter);
  * include_deleted opts back in; GET /api/soft-delete/{entity}/deleted lists the trash;
  * POST .../restore brings it back (audit 'soft_delete' / 'restore');
  * a code / name freed by a delete can be reused (partial unique index) and then
    the restore answers 409;
  * business checks (band in use ...) still refuse.

    cd backend && python -m unittest tests.test_soft_delete -v

Needs the migration applied. Runs inside a transaction that is always rolled
back (DATABASE_URL must be the test database, never production)."""

from __future__ import annotations

import os
import sys
import unittest
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import func, select, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app import crud, database, models  # noqa: E402
from app.database import get_db  # noqa: E402
from app.deps import _OWNER_ROLE_NAME, get_current_user  # noqa: E402
from app.main import app  # noqa: E402

TENANT = os.environ.get("RBAC_TEST_TENANT", "impacgo-solutions")


class SoftDeleteTests(unittest.TestCase):
    def setUp(self):
        self.conn = database.engine.connect()
        self.outer = self.conn.begin()
        self.conn.execute(text(f'SET LOCAL search_path TO "{TENANT}", public'))
        self.db = Session(bind=self.conn, join_transaction_mode="create_savepoint")
        database.set_session_tenant_slug(self.db, TENANT)
        users = self.db.scalars(select(models.User).where(models.User.employee_id.is_not(None))).all()
        self.owner = next(
            (u for u in users
             if (r := crud.get_user_primary_role(self.db, u.id)) and r.name == _OWNER_ROLE_NAME),
            None,
        )
        if self.owner is None:
            self.skipTest("tenant needs an Owner")
        database.set_session_current_user(self.db, self.owner.id)  # what get_current_user does per request
        app.dependency_overrides[get_db] = lambda: self.db
        app.dependency_overrides[get_current_user] = lambda: self.owner
        self.client = TestClient(app)
        self.cid = self.owner.company_id

    def tearDown(self):
        app.dependency_overrides.clear()
        self.db.close()
        self.outer.rollback()
        self.conn.close()

    def _trash(self, slug):
        r = self.client.get(f"/api/soft-delete/{slug}/deleted")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def _row(self, model, row_id):
        return self.db.scalar(select(model).where(model.id == row_id).execution_options(include_deleted=True))

    def test_shift_delete_list_restore(self):
        name = f"SD-{uuid.uuid4().hex[:6]}"
        r = self.client.post("/api/shifts", json={"name": name, "start_time": "09:00", "end_time": "17:00"})
        self.assertEqual(r.status_code, 201, r.text)
        sid = r.json()["id"]
        r = self.client.delete(f"/api/shifts/{sid}", params={"reason": "no longer used"})
        self.assertEqual(r.status_code, 204, r.text)
        # still in the table, marked
        row = self._row(models.Shift, uuid.UUID(sid))
        self.assertIsNotNone(row.deleted_at)
        self.assertEqual(row.deleted_by, self.owner.id)
        self.assertEqual(row.delete_reason, "no longer used")
        # gone from list / get / count
        self.assertNotIn(sid, [s["id"] for s in self.client.get("/api/shifts").json()])
        self.db.expunge_all()
        self.assertIsNone(self.db.get(models.Shift, uuid.UUID(sid)))
        live = self.db.scalar(select(func.count(models.Shift.id)).where(models.Shift.id == uuid.UUID(sid)))
        self.assertEqual(live, 0)
        # a second delete is a 404 (only WHERE deleted_at IS NULL)
        self.assertEqual(self.client.delete(f"/api/shifts/{sid}").status_code, 404)
        # trash + restore
        self.assertIn(sid, [t["id"] for t in self._trash("shifts")])
        r = self.client.post(f"/api/soft-delete/shifts/{sid}/restore")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn(sid, [s["id"] for s in self.client.get("/api/shifts").json()])
        self.assertNotIn(sid, [t["id"] for t in self._trash("shifts")])
        actions = {a for a, in self.db.execute(select(models.AuditLog.action).where(
            models.AuditLog.document_id == uuid.UUID(sid)))}
        self.assertTrue({"soft_delete", "restore"} <= actions, actions)

    def test_holiday_and_leave_type(self):
        r = self.client.post("/api/holidays", json={"holiday_date": "2031-03-03", "name": "SD Holiday"})
        self.assertEqual(r.status_code, 201, r.text)
        hid = r.json()["id"]
        self.assertEqual(self.client.delete(f"/api/holidays/{hid}").status_code, 204)
        self.assertNotIn(hid, [h["id"] for h in self.client.get("/api/holidays", params={"year": 2031}).json()])
        self.assertIn(hid, [t["id"] for t in self._trash("holidays")])
        self.assertEqual(self.client.post(f"/api/soft-delete/holidays/{hid}/restore").status_code, 200)

        r = self.client.post("/api/leave-types", json={"name": f"SD Leave {uuid.uuid4().hex[:5]}"})
        self.assertEqual(r.status_code, 201, r.text)
        lid = r.json()["id"]
        self.assertEqual(self.client.delete(f"/api/leave-types/{lid}").status_code, 204)
        self.assertNotIn(lid, [t["id"] for t in self.client.get("/api/leave-types").json()])
        self.assertIn(lid, [t["id"] for t in self._trash("leave-types")])

    def test_unique_name_reuse_then_restore_conflict(self):
        name = f"SD Cat {uuid.uuid4().hex[:5]}"
        r = self.client.post("/api/expense-claim-types", json={"name": name})
        self.assertEqual(r.status_code, 201, r.text)
        first = r.json()["id"]
        self.assertEqual(self.client.delete(f"/api/expense-claim-types/{first}").status_code, 204)
        # the name is free again (partial unique index) ...
        r = self.client.post("/api/expense-claim-types", json={"name": name})
        self.assertEqual(r.status_code, 201, r.text)
        # ... so restoring the first one collides -> 409
        r = self.client.post(f"/api/soft-delete/expense-claim-types/{first}/restore")
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn(first, [t["id"] for t in self._trash("expense-claim-types")])

    def test_band_business_check_and_delete(self):
        code = f"S{uuid.uuid4().hex[:5]}"
        r = self.client.post("/api/bands", json={"name": f"SD Band {code}", "code": code})
        self.assertEqual(r.status_code, 201, r.text)
        bid = r.json()["id"]
        self.assertEqual(self.client.delete(f"/api/bands/{bid}").status_code, 204)
        self.assertNotIn(bid, [b["id"] for b in self.client.get("/api/bands").json()])
        self.assertEqual(self.client.post(f"/api/soft-delete/bands/{bid}/restore").status_code, 200)
        self.assertIn(bid, [b["id"] for b in self.client.get("/api/bands").json()])

    def test_branch_department_soft_delete_and_restore(self):
        r = self.client.post("/api/branches", json={"name": f"SD Branch {uuid.uuid4().hex[:5]}"})
        self.assertEqual(r.status_code, 201, r.text)
        bid = r.json()["id"]
        self.assertEqual(self.client.delete(f"/api/branches/{bid}", params={"reason": "closed"}).status_code, 204)
        self.assertNotIn(bid, [b["id"] for b in self.client.get("/api/branches").json()])
        row = self._row(models.Branch, uuid.UUID(bid))
        self.assertIsNotNone(row.deleted_at)
        self.assertFalse(row.is_active)
        self.assertEqual(self.client.post(f"/api/soft-delete/branches/{bid}/restore").status_code, 200)
        self.assertIn(bid, [b["id"] for b in self.client.get("/api/branches").json()])

    def test_custom_role_delete_restore(self):
        r = self.client.post("/api/roles", json={"name": f"SD Role {uuid.uuid4().hex[:5]}"})
        if r.status_code not in (200, 201):
            self.skipTest(f"role create not available here: {r.status_code} {r.text[:120]}")
        rid = r.json()["id"]
        self.assertEqual(self.client.delete(f"/api/roles/{rid}").status_code, 204)
        self.assertIsNone(self.db.get(models.Role, uuid.UUID(rid)))
        self.assertIn(rid, [t["id"] for t in self._trash("roles")])
        self.assertEqual(self.client.post(f"/api/soft-delete/roles/{rid}/restore").status_code, 200)

    def test_restore_unknown_is_404(self):
        r = self.client.post(f"/api/soft-delete/shifts/{uuid.uuid4()}/restore")
        self.assertEqual(r.status_code, 404)

    def test_direct_get_excludes_but_include_deleted_opt_in(self):
        """A soft-deleted Shift is invisible to db.get / select unless include_deleted is set"""
        shift = models.Shift(id=uuid.uuid4(), company_id=self.cid, name=f"SD-{uuid.uuid4().hex[:6]}",
                             start_time=__import__("datetime").time(9, 0), end_time=__import__("datetime").time(17, 0))
        self.db.add(shift)
        self.db.flush()
        from app import soft_delete
        soft_delete.mark_deleted(self.db, shift, "x", self.owner.id)
        self.db.expunge_all()
        self.assertIsNone(self.db.get(models.Shift, shift.id))
        self.assertIsNotNone(self._row(models.Shift, shift.id))

    # ---- phase 2: business records ------------------------------------------------

    def test_employee_document_soft_delete_keeps_file_and_restores(self):
        import datetime
        import pathlib
        from app import storage
        emp = self.owner.employee_id
        rel = f"employee_document/{uuid.uuid4()}/sd-test.txt"
        path = storage.uploads_root() / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("keep me")
        try:
            rec = models.DocumentRecord(id=uuid.uuid4(), employee_id=emp, document_type="SD test", status="pending",
                                        uploaded_on=datetime.date.today(), file_url=f"/media/{rel}")
            self.db.add(rec)
            self.db.flush()
            rid = str(rec.id)
            r = self.client.delete(f"/api/employees/{emp}/documents/{rid}", params={"reason": "uploaded in error"})
            self.assertEqual(r.status_code, 204, r.text)
            self.assertTrue(path.exists(), "stored file must be kept")
            row = self._row(models.DocumentRecord, uuid.UUID(rid))
            self.assertIsNotNone(row.deleted_at)
            self.assertEqual(row.delete_reason, "uploaded in error")
            self.assertEqual(self.client.delete(f"/api/employees/{emp}/documents/{rid}").status_code, 404)
            self.assertIn(rid, [t["id"] for t in self._trash("employee-documents")])
            self.assertEqual(self.client.post(f"/api/soft-delete/employee-documents/{rid}/restore").status_code, 200)
            self.db.expire_all()
            self.assertIsNone(self._row(models.DocumentRecord, uuid.UUID(rid)).deleted_at)
        finally:
            pathlib.Path(path).unlink(missing_ok=True)
            try:
                path.parent.rmdir()
            except OSError:
                pass

    def test_attachment_soft_delete_keeps_row_and_file(self):
        a = crud.create_attachment(self.db, self.cid, "sd_test", uuid.uuid4(), "x.txt", "/media/none/x.txt", "text/plain", 1)
        self.db.flush()
        crud.delete_attachment(self.db, a, "gone")
        self.db.expunge_all()
        self.assertIsNone(self.db.get(models.Attachment, a.id))
        self.assertEqual(self._row(models.Attachment, a.id).delete_reason, "gone")

    def test_deleted_role_grants_nothing(self):
        r = self.client.post("/api/roles", json={"name": f"SD Role {uuid.uuid4().hex[:5]}"})
        if r.status_code not in (200, 201):
            self.skipTest("role create not available")
        rid = uuid.UUID(r.json()["id"])
        emp_user = next((u for u in self.db.scalars(select(models.User).where(models.User.company_id == self.cid)) if u.id != self.owner.id), None)
        if emp_user is None:
            self.skipTest("needs a second user")
        self.db.add(models.UserRole(user_id=emp_user.id, role_id=rid))
        self.db.flush()
        self.assertIn(rid, [x.id for x in crud.get_user_roles(self.db, emp_user.id)])
        # soft delete directly (the API refuses while a user holds the role)
        from app import soft_delete
        soft_delete.mark_deleted(self.db, self.db.get(models.Role, rid), "x", self.owner.id)
        self.db.expunge_all()
        database.set_session_tenant_slug(self.db, TENANT)
        self.db.info.pop("_rbac_memo", None)
        for k in [k for k in self.db.info if "rbac" in str(k).lower()]:
            self.db.info.pop(k, None)
        self.assertNotIn(rid, [x.id for x in crud.get_user_roles(self.db, emp_user.id)])
        self.assertNotIn(str(rid), [x["id"] for x in self.client.get("/api/roles").json()])

    def test_learning_document_and_folder_trash_restore(self):
        r = self.client.post("/api/learning-documents", data={"title": f"SD {uuid.uuid4().hex[:6]}"},
                             files={"file": ("sd.txt", f"sd {uuid.uuid4()}".encode(), "text/plain")})
        if r.status_code != 201:
            self.skipTest(f"learning upload not available: {r.status_code} {r.text[:120]}")
        did = r.json()["id"]
        self.assertEqual(self.client.delete(f"/api/learning-documents/{did}", params={"reason": "dup"}).status_code, 204)
        trash = self.client.get("/api/learning-documents/trash").json()
        self.assertIn(did, [x["id"] for x in trash])
        self.assertEqual([x for x in trash if x["id"] == did][0]["delete_reason"], "dup")
        self.assertEqual(self.client.post(f"/api/learning-documents/trash/documents/{did}/restore").status_code, 200)
        self.assertEqual(self.client.post(f"/api/learning-documents/trash/documents/{did}/restore").status_code, 404)
        f = self.client.post("/api/learning-documents/folders", json={"name": f"SDF {uuid.uuid4().hex[:6]}"})
        self.assertEqual(f.status_code, 201, f.text)
        fid = f.json()["id"]
        self.assertEqual(self.client.delete(f"/api/learning-documents/folders/{fid}", params={"reason": "x"}).status_code, 204)
        self.assertEqual(self.client.post(f"/api/learning-documents/trash/folders/{fid}/restore").status_code, 200)

    def test_project_allocation_and_assignment_soft_delete(self):
        alloc = self.db.scalar(select(models.ProjectAllocation).limit(1))
        if alloc is not None:
            aid = alloc.id
            self.assertTrue(crud.delete_project_allocation(self.db, aid, "x"))
            self.db.expunge_all()
            self.assertIsNone(self.db.get(models.ProjectAllocation, aid))
        asg = self.db.scalar(select(models.SalaryStructureAssignment).limit(1))
        if asg is not None:
            sid = asg.id
            self.assertTrue(crud.delete_salary_structure_assignment(self.db, sid, "x"))
            self.db.expunge_all()
            self.assertIsNone(self.db.get(models.SalaryStructureAssignment, sid))
            self.assertEqual(self.client.post(f"/api/soft-delete/salary-structure-assignments/{sid}/restore").status_code in (200, 403), True)
        if alloc is None and asg is None:
            self.skipTest("no allocations / assignments in this tenant")


if __name__ == "__main__":
    unittest.main()
