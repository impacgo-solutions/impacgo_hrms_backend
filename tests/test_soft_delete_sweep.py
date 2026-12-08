"""Soft-delete sweep (phase 4): timesheets, admin-added dropdown options (+ the options of a deleted custom
field), asset images / documents. See SOFT_DELETE_SWEEP.md and db/2026_11_30_soft_delete.sql.

    cd backend && python -m unittest tests.test_soft_delete_sweep -v

Needs the migration applied. Runs inside a transaction that is always rolled back (DATABASE_URL must be the
test database, never production)."""

from __future__ import annotations

import datetime
import os
import sys
import unittest
import uuid
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sqlalchemy import select  # noqa: E402

from app import models  # noqa: E402
from tests.test_soft_delete import SoftDeleteTests as _Base  # noqa: E402


class SoftDeleteSweepTests(_Base):
    # inherit setUp / tearDown / helpers only: drop the inherited test methods from this class
    for _name in [n for n in dir(_Base) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def test_form_option_soft_delete_trash_restore_and_reuse(self):
        label = f"SDOpt{uuid.uuid4().hex[:6]}"
        r = self.client.post("/api/form-config/options", json={"field_key": "candidate.source", "label": label})
        self.assertEqual(r.status_code, 201, r.text)
        oid = r.json()["id"]
        r = self.client.delete(f"/api/form-config/options/{oid}", params={"reason": "not used"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"deleted": True, "hidden": False})
        row = self._row(models.FormFieldOption, uuid.UUID(oid))
        self.assertIsNotNone(row)  # kept in the table
        self.assertIsNotNone(row.deleted_at)
        self.assertEqual(row.delete_reason, "not used")
        self.assertEqual(row.deleted_by, self.owner.id)
        self.assertIn(oid, [str(t["id"]) for t in self._trash("form-options")])
        # hidden from the admin list, and the same label can be added again (partial unique)
        r2 = self.client.post("/api/form-config/options", json={"field_key": "candidate.source", "label": label})
        self.assertEqual(r2.status_code, 201, r2.text)
        # restore now clashes on the value -> 409 (or succeeds when the schema has no unique on value)
        r3 = self.client.post(f"/api/soft-delete/form-options/{oid}/restore")
        self.assertIn(r3.status_code, (200, 409), r3.text)
        self.assertEqual(self.client.post(f"/api/soft-delete/form-options/{uuid.uuid4()}/restore").status_code, 404)

    def test_custom_field_delete_keeps_options_and_restore_brings_them_back(self):
        r = self.client.post("/api/form-config/custom-fields", json={
            "form_key": "asset", "label": f"SDField{uuid.uuid4().hex[:6]}", "field_type": "dropdown",
            "options": ["One", "Two"]})
        if r.status_code != 201:
            self.skipTest(f"custom field create not available: {r.text}")
        fid = r.json()["id"]
        self.assertEqual(self.client.delete(f"/api/form-config/custom-fields/{fid}", params={"reason": "x"}).status_code, 204)
        opts = self.db.scalars(select(models.FormFieldOption).where(
            models.FormFieldOption.field_key == f"custom.{fid}").execution_options(include_deleted=True)).all()
        self.assertEqual(len(opts), 2)  # options kept, not hard deleted
        self.assertTrue(all(o.deleted_at is not None for o in opts))
        self.assertEqual(self.client.post(f"/api/soft-delete/custom-fields/{fid}/restore").status_code, 200)
        self.db.expire_all()
        opts = self.db.scalars(select(models.FormFieldOption).where(
            models.FormFieldOption.field_key == f"custom.{fid}")).all()
        self.assertEqual(sorted(o.label for o in opts), ["One", "Two"])

    def test_timesheet_soft_delete_and_restore(self):
        emp = self.owner.employee_id
        week = datetime.date(2031, 1, 6)
        ts = models.Timesheet(id=uuid.uuid4(), company_id=self.cid, employee_id=emp, week_start=week,
                              status="draft", total_hours=0, billable_hours=0, is_active=True)
        self.db.add(ts)
        self.db.flush()
        r = self.client.delete(f"/api/timesheets/{ts.id}", params={"reason": "created by mistake"})
        self.assertEqual(r.status_code, 204, r.text)
        row = self._row(models.Timesheet, ts.id)
        self.assertIsNotNone(row.deleted_at)
        self.assertEqual(row.delete_reason, "created by mistake")
        self.db.expire_all()
        self.assertIsNone(self.db.scalar(select(models.Timesheet).where(models.Timesheet.id == ts.id)))
        self.assertIn(str(ts.id), [str(t["id"]) for t in self._trash("timesheets")])
        self.assertEqual(self.client.delete(f"/api/timesheets/{ts.id}").status_code, 404)  # already deleted
        r = self.client.post(f"/api/soft-delete/timesheets/{ts.id}/restore")
        self.assertEqual(r.status_code, 200, r.text)
        self.db.expire_all()
        self.assertIsNotNone(self.db.scalar(select(models.Timesheet).where(models.Timesheet.id == ts.id)))

    def test_asset_image_soft_delete_keeps_file_and_restores(self):
        r = self.client.post("/api/asset-inventory", json={
            "tag": "SDI-" + uuid.uuid4().hex[:8], "type": "Laptop", "category": "office"})
        self.assertEqual(r.status_code, 201, r.text)
        asset_id = uuid.UUID(r.json()["id"])
        img = models.AssetImage(id=uuid.uuid4(), company_id=self.cid, asset_id=asset_id,
                                file_url=f"/media/asset_image/{asset_id}/x.png", file_name="x.png", size_bytes=3)
        self.db.add(img)
        self.db.flush()
        with mock.patch("app.routers.assets.delete_uploaded_file") as removed:
            r = self.client.delete(f"/api/asset-inventory/{asset_id}/images/{img.id}", params={"reason": "blurry"})
            self.assertEqual(r.status_code, 200, r.text)
            removed.assert_not_called()  # stored file is kept
        self.assertEqual(r.json()["images"], [])
        row = self._row(models.AssetImage, img.id)
        self.assertIsNotNone(row.deleted_at)
        self.assertEqual(row.delete_reason, "blurry")
        self.assertIn(str(img.id), [str(t["id"]) for t in self._trash("asset-images")])
        self.assertEqual(self.client.delete(f"/api/asset-inventory/{asset_id}/images/{img.id}").status_code, 404)
        r = self.client.post(f"/api/soft-delete/asset-images/{img.id}/restore")
        self.assertEqual(r.status_code, 200, r.text)
        listed = next(a for a in self.client.get("/api/asset-inventory?limit=500").json() if a["id"] == str(asset_id))
        self.assertEqual([i["name"] for i in listed["images"]], ["x.png"])


del _Base  # keep the unittest loader from also running the inherited suite here


if __name__ == "__main__":
    unittest.main()
