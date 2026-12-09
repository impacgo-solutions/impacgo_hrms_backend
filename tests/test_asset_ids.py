"""Asset ID Format (Administration > General Settings > Document ID Formats >
Asset ID) generating the Asset Tag of every new asset.

    cd backend && venv/Scripts/python -m unittest tests.test_asset_ids -v

Real routes against the dev DB inside a transaction that is always rolled back.
"""

from __future__ import annotations

import os
import sys
import unittest
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sqlalchemy import select  # noqa: E402

from app import document_numbers, models  # noqa: E402
from tests.test_qa_employees_org import _QABase  # noqa: E402


class AssetIdFormatTests(_QABase):
    def create(self, **extra):
        r = self.client.post("/api/asset-inventory", json={"type": "Laptop", "category": "office", **extra})
        return r

    def preview(self):
        r = self.client.get("/api/settings/id-formats/asset/preview")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["next_code"]

    def test_listed_with_the_other_formats_default_ast_three_digits(self):
        formats = {f["doctype"]: f for f in self.client.get("/api/settings/id-formats").json()}
        self.assertIn("asset", formats)
        self.assertEqual(formats["asset"]["label"], "Asset ID")
        self.assertTrue({"project", "travel_request", "expense_report"} <= set(formats))
        series = document_numbers.get_series(self.db, self.company_id, "asset")
        if (series.prefix, series.padding, series.suffix) == ("AST-", 3, ""):
            self.assertRegex(formats["asset"]["next_code"], r"^AST-\d{3,}$")

    def test_new_assets_get_sequential_unique_tags_from_the_format(self):
        expected = self.preview()
        a = self.create()
        self.assertEqual(a.status_code, 201, a.text)
        self.assertEqual(a.json()["tag"], expected)
        b = self.create().json()["tag"]
        c = self.create().json()["tag"]
        self.assertEqual(len({a.json()["tag"], b, c}), 3)
        n = lambda t: int(t.removeprefix(document_numbers.get_series(self.db, self.company_id, "asset").prefix))  # noqa: E731
        self.assertEqual([n(b), n(c)], [n(a.json()["tag"]) + 1, n(a.json()["tag"]) + 2])
        listed = {x["tag"] for x in self.client.get("/api/asset-inventory?limit=500").json()}
        self.assertTrue({a.json()["tag"], b, c} <= listed)

    def test_admin_customised_format_is_used(self):
        r = self.client.patch("/api/settings/id-formats/asset",
                              json={"prefix": "IT-AST-", "suffix": "", "padding": 4, "next_number": 500,
                                    "include_year": False})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["next_code"], "IT-AST-0500")
        self.assertEqual(self.preview(), "IT-AST-0500")
        self.assertEqual(self.create().json()["tag"], "IT-AST-0500")
        self.assertEqual(self.create().json()["tag"], "IT-AST-0501")
        # a tag already in use is skipped, never duplicated
        self.assertEqual(self.create(tag="IT-AST-0502").status_code, 201)
        self.assertEqual(self.create().json()["tag"], "IT-AST-0503")

    def test_existing_assets_and_other_formats_unaffected(self):
        before_tags = dict(self.db.execute(select(models.AssetInventoryItem.id, models.AssetInventoryItem.asset_tag)
                                           .where(models.AssetInventoryItem.company_id == self.company_id)).all())
        before_series = {s.doctype: (s.prefix, s.suffix, s.padding, s.fiscal_infix, s.current_no)
                         for s in self.db.scalars(select(models.NumberSeries).where(
                             models.NumberSeries.company_id == self.company_id,
                             models.NumberSeries.doctype != "asset"))}
        self.client.patch("/api/settings/id-formats/asset", json={"prefix": "QA-", "padding": 3, "next_number": 1})
        self.create()
        self.create()
        after_tags = dict(self.db.execute(select(models.AssetInventoryItem.id, models.AssetInventoryItem.asset_tag)
                                          .where(models.AssetInventoryItem.id.in_(list(before_tags)))).all())
        self.assertEqual(after_tags, before_tags)
        self.db.expire_all()
        after_series = {s.doctype: (s.prefix, s.suffix, s.padding, s.fiscal_infix, s.current_no)
                        for s in self.db.scalars(select(models.NumberSeries).where(
                            models.NumberSeries.company_id == self.company_id,
                            models.NumberSeries.doctype != "asset"))}
        self.assertEqual(after_series, before_series)

    def test_given_tag_still_checked_for_duplicates(self):
        tag = self.create().json()["tag"]
        self.assertEqual(self.create(tag=tag).status_code, 409)

    # ── server-side paging (Performance & Scalability Guide s1/s2) ──
    def walk(self, path, **params):
        """Every row of `path` by following X-Next-Cursor, 2 rows a page."""
        rows, cursor = [], None
        for _ in range(500):
            q = {**params, "limit": 2, **({"cursor": cursor} if cursor else {})}
            r = self.client.get(path, params=q)
            self.assertEqual(r.status_code, 200, r.text)
            rows += r.json()
            cursor = r.headers.get("x-next-cursor")
            if not cursor:
                return rows
            self.assertIn("X-Next-Cursor", r.headers.get("access-control-expose-headers", ""))
        self.fail("cursor never ended")

    def test_lists_page_by_cursor_and_filter_on_the_server(self):
        marker = "QAPG" + uuid.uuid4().hex[:6].upper()
        tags = [self.create(tag=f"{marker}-{i}", model=f"{marker} model").json()["tag"] for i in range(5)]
        emp = self.template_emp
        # Inventory: search + cursor -> exactly our 5, newest created first (default list order), no repeats.
        found = self.walk("/api/asset-inventory", q=marker.lower())
        self.assertEqual([a["tag"] for a in found], list(reversed(tags)))
        full = self.walk("/api/asset-inventory")
        self.assertEqual(len(full), len({a["id"] for a in full}))
        self.assertEqual(len(full), len(self.client.get("/api/asset-inventory", params={"limit": 500}).json()))
        avail = {a["tag"] for a in self.walk("/api/asset-inventory", status="available")}
        self.assertTrue(set(tags) <= avail)
        # Assign all 5, return 3: active / returned / per-employee slices.
        ids = []
        for t in tags:
            r = self.client.post("/api/asset-assignments",
                                 json={"asset_tag": t, "employee_id": str(emp.id), "assigned_on": "2026-01-05"})
            self.assertEqual(r.status_code, 201, r.text)
            self.assertEqual(r.json()["asset_model"], f"{marker} model")
            ids.append(r.json()["id"])
        for i in ids[:3]:
            r = self.client.patch(f"/api/asset-assignments/{i}/return",
                                  json={"returned_on": "2026-02-01", "return_condition": "Good"})
            self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse({a["tag"] for a in self.walk("/api/asset-inventory", status="available")} & set(tags[3:]))
        active = self.walk("/api/asset-assignments", active="true")
        self.assertTrue(set(ids[3:]) <= {a["id"] for a in active})
        self.assertFalse(set(ids[:3]) & {a["id"] for a in active})
        self.assertTrue(all(a["returned_on"] is None for a in active))
        returned = self.walk("/api/asset-assignments", returned="true")
        self.assertTrue(set(ids[:3]) <= {a["id"] for a in returned})
        self.assertEqual(len(returned), len({a["id"] for a in returned}))
        dates = [a["returned_on"] for a in returned]
        self.assertEqual(dates, sorted(dates, reverse=True))
        mine = {a["id"] for a in self.walk("/api/asset-assignments", employee_id=str(emp.id))}
        self.assertTrue(set(ids) <= mine)
        # Recovery deductions: pending vs decided, both cursor-walkable.
        made = []
        for _ in range(3):
            r = self.client.post("/api/asset-recovery-deductions", json={
                "employee_id": str(emp.id), "amount": 100, "target_period_month": 3, "target_period_year": 2026})
            self.assertEqual(r.status_code, 201, r.text)
            made.append(r.json()["id"])
        r = self.client.patch(f"/api/asset-recovery-deductions/{made[0]}/decision", json={"status": "rejected"})
        self.assertEqual(r.status_code, 200, r.text)
        open_ids = {d["id"] for d in self.walk("/api/asset-recovery-deductions", open_only="true")}
        hist = self.walk("/api/asset-recovery-deductions", history="true")
        self.assertEqual(set(made[1:]) & open_ids, set(made[1:]))
        self.assertIn(made[0], {d["id"] for d in hist})
        self.assertFalse(open_ids & {d["id"] for d in hist})
        everything = self.walk("/api/asset-recovery-deductions")
        self.assertEqual(len(everything), len({d["id"] for d in everything}))
        # Asset requests + document records walk without repeats.
        for path in ("/api/asset-requests", "/api/document-records"):
            rows = self.walk(path)
            self.assertEqual(len(rows), len({x["id"] for x in rows}), path)
        # A garbage cursor is a 400, not a 500.
        for path in ("/api/asset-inventory", "/api/asset-assignments", "/api/asset-requests",
                     "/api/asset-recovery-deductions", "/api/document-records"):
            self.assertEqual(self.client.get(path, params={"cursor": "%%bad"}).status_code, 400, path)


if __name__ == "__main__":
    unittest.main()
