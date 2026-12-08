"""Asset inventory search via one trigram-indexed expression
(Performance & Scalability Guide s9 "Slow search -> trigram").

    cd backend && venv/Scripts/python -m unittest tests.test_asset_search_trgm -v

Read-only against the dev DB (every tenant schema with assets); rolled back.
"""

from __future__ import annotations

import os
import re
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sqlalchemy import or_, select, text  # noqa: E402

from app import crud, models  # noqa: E402
from app.database import SessionLocal  # noqa: E402

SQL_FILE = os.path.join(os.path.dirname(__file__), "..", "db", "2026_12_03_asset_search_trgm.sql")
item = models.AssetInventoryItem


def _old_predicate(pat):
    """The search predicate before this change: per-column ILIKE, OR-ed."""
    return or_(*(col.ilike(pat, escape="\\") for col in (
        item.asset_tag, item.asset_name, item.model, item.serial_number, item.asset_type)))


class AssetSearchTrigram(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = SessionLocal()
        cls.schemas = [r[0] for r in cls.db.execute(text(
            "SELECT schemaname FROM pg_tables WHERE tablename = 'hcm_asset_inventory' ORDER BY schemaname"))]

    @classmethod
    def tearDownClass(cls):
        cls.db.rollback()
        cls.db.close()

    def tearDown(self):
        self.db.rollback()  # drops the SET LOCALs

    def _use(self, schema):
        self.db.execute(text(f'SET LOCAL search_path TO "{schema}", public'))

    def test_expression_matches_sql_file(self):
        with open(SQL_FILE, encoding="utf-8") as f:
            sql = f.read()
        # Verbatim in the header comment, and quote-doubled inside format().
        self.assertIn(crud.ASSET_SEARCH_INDEX_SQL, sql)
        self.assertIn("USING gin ((" + crud.ASSET_SEARCH_INDEX_SQL.replace("'", "''") + ") public.gin_trgm_ops)", sql)
        # ...and asset_search_expr() compiles to the same expression.
        compiled = str(crud.asset_search_expr().compile(compile_kwargs={"literal_binds": True}))
        norm = lambda s: re.sub(r"\s+", "", s.replace("(", "").replace(")", "").replace("hcm_asset_inventory.", "")).lower()
        self.assertEqual(norm(compiled), norm(crud.ASSET_SEARCH_INDEX_SQL))

    def test_new_predicate_returns_exactly_the_old_rows(self):
        checked = 0
        for schema in self.schemas:
            self._use(schema)
            rows = self.db.execute(select(item.asset_tag, item.asset_name, item.model, item.serial_number,
                                          item.asset_type).limit(40)).all()
            if not rows:
                continue
            terms = {"a", "1", "lap", "DELL", "%", "_", "\\", "-0", " ", "zzzz-nope"}
            for r in rows:
                vals = [v for v in r if v]
                for v in vals:
                    terms |= {v, v[:3], v[-4:].upper(), v[1:5]}
                if len(vals) >= 2:  # spans two columns: matches the concat only
                    terms.add(f"{vals[0][-2:]} {vals[1][:2]}")
            for term in terms:
                pat = f"%{crud.escape_like(term.strip() or term)}%"
                old = set(self.db.scalars(select(item.id).where(_old_predicate(pat))))
                new_q = select(item.id).where(crud.asset_search_expr().ilike(pat, escape="\\"),
                                              or_(*(c.ilike(pat, escape="\\") for c in crud.asset_search_columns())))
                self.assertEqual(set(self.db.scalars(new_q)), old, f"{schema}: {term!r}")
                checked += 1
            # The real function too (per company, with paging order).
            for cid in self.db.scalars(select(item.company_id).distinct()):
                for term in ("a", rows[0][0][:3]):
                    pat = f"%{crud.escape_like(term)}%"
                    old = list(self.db.scalars(select(item.id).where(item.company_id == cid, _old_predicate(pat))
                                               .order_by(item.asset_tag, item.id)))
                    got = [a.id for a in crud.list_asset_inventory(self.db, cid, search=term)]
                    self.assertEqual(got, old, f"{schema}: {term!r}")
        self.assertGreater(checked, 0, "no asset rows in the dev DB to compare")

    def test_index_is_usable(self):
        schema = None
        for s in self.schemas:
            if self.db.execute(text("SELECT 1 FROM pg_indexes WHERE schemaname = :s AND indexname = "
                                    "'ix_asset_inv_search_trgm'"), {"s": s}).first():
                schema = s
                break
        if schema is None:
            self.skipTest("db/2026_12_03_asset_search_trgm.sql not applied")
        self._use(schema)
        self.db.execute(text("SET LOCAL enable_seqscan = off"))
        q = select(item.id).where(crud.asset_search_expr().ilike("%dell%", escape="\\"))
        comp = q.compile(dialect=self.db.get_bind().dialect)
        plan = "\n".join(r[0] for r in self.db.connection().exec_driver_sql("EXPLAIN " + comp.string, comp.params))
        self.assertIn("ix_asset_inv_search_trgm", plan)


if __name__ == "__main__":
    unittest.main()
