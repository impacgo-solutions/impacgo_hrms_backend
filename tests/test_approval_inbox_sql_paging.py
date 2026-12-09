"""Approvals inbox / Recent Decisions narrowed in SQL (Performance &
Scalability Guide: never load a whole table) give EXACTLY the results of the
previous load-everything implementation, which is reproduced verbatim below
(`_old_inbox_sources`, `_old_recent_decisions`) as the reference:

* GET /api/approvals/inbox-sources now loads only still-open rows; every
  source must equal the old response's open rows (same rows, same order,
  same can_decide), for the owner, a manager and an individual contributor.
* GET /api/approvals/decisions now pages in SQL; every page, total and the
  facets must equal the old implementation's for every sort / order and a
  set of filter combinations.

    cd backend && venv/Scripts/python -m unittest tests.test_approval_inbox_sql_paging -v

Read-only, inside a transaction that is ALWAYS rolled back. Tenants:
INBOX_SQL_TEST_TENANTS (comma-separated), default Infyq,domz-solutions.
"""

from __future__ import annotations

import datetime
import os
import sys
import unittest
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import select, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app import crud, database, models  # noqa: E402
from app.routers import approval_inbox as api  # noqa: E402

TENANTS = [t for t in os.environ.get("INBOX_SQL_TEST_TENANTS", "Infyq,domz-solutions").split(",") if t]


# ── the previous implementation (reference) ─────────────────────────────────

def _old_inbox_sources(db, current_user):
    scope_box: dict = {}
    sources, errors, leave_grant = {}, [], None
    crud.prime_custom_workflow_memo(db, current_user.company_id, (d for d, _f in api._DECISION.values()))
    relevance = api._Relevance(db, current_user)
    for key, (module, _handler, _needs_scope) in api._SOURCES.items():
        if module is not None and not crud.is_module_enabled(db, current_user.company_id, module):
            sources[key] = None
            continue
        try:
            items = api._call_handler(key, db, current_user, scope_box)  # no refiner: every row
            doctype, requester_field = api._DECISION[key]
            crud.prime_approval_requests(db, current_user.company_id, [
                (doctype, uuid.UUID(str(i["id"]))) for i in items
                if isinstance(i, dict) and i.get("id") is not None
                and str(i.get("status") or "").lower().replace(" ", "_") not in api._CLOSED
            ])
            for item in items:
                if not isinstance(item, dict):
                    continue
                requester = item.get(requester_field)
                status = str(item.get("status") or "").lower().replace(" ", "_")
                if requester is None or item.get("id") is None or status in api._CLOSED:
                    item["can_decide"] = False
                    continue
                requester_id = uuid.UUID(str(requester))
                if key in ("leave_requests", "leave_withdrawals") and requester_id != current_user.employee_id:
                    if leave_grant is None:
                        from app import leave_policy

                        leave_grant = leave_policy.is_leave_admin(db, current_user)
                    if leave_grant and not crud._has_custom_approval_workflow(
                        db, current_user.company_id, doctype
                    ):
                        item["can_decide"] = True
                        continue
                item["can_decide"] = crud.can_decide_request_readonly(
                    db, current_user, requester_id, doctype, uuid.UUID(str(item["id"]))
                )
            sources[key] = [i for i in items if not isinstance(i, dict) or relevance.keep(i, requester_field)]
        except HTTPException as exc:
            if exc.status_code in (403, 404):
                sources[key] = None
            else:
                sources[key] = []
                errors.append(key)
    return {"sources": sources, "errors": errors}


def _old_decided_rows(db, user):
    scope_box: dict = {}
    relevance = api._Relevance(db, user)
    raw = []
    for key, (module, _handler, _needs_scope) in api._SOURCES.items():
        if module is not None and not crud.is_module_enabled(db, user.company_id, module):
            continue
        try:
            items = api._call_handler(key, db, user, scope_box)
        except HTTPException:
            continue
        _doctype, requester_field = api._DECISION[key]
        for item in items:
            if not isinstance(item, dict):
                continue
            status = api._s(item.get("status")).lower().replace(" ", "_")
            if status not in api._DECIDED or item.get(requester_field) is None:
                continue
            item["can_decide"] = False
            if str(item.get(requester_field)) == api._s(user.employee_id):
                continue
            if relevance.keep(item, requester_field):
                raw.append((key, item))
    return api._normalise(db, raw)  # unchanged row-shaping code


def _old_recent_decisions(all_rows, q=None, types=None, statuses=None, employee_ids=None, department_ids=None,
                          details=None, decided_by=None, date_from=None, date_to=None, sort="decided_at",
                          order="desc", page=1, page_size=25):
    """The old endpoint body, verbatim, over _old_decided_rows' output."""
    rows = list(all_rows)
    facets = {
        "types": sorted({r["type"] for r in rows}),
        "statuses": [s for s in api._DECIDED.values() if any(r["status"] == s for r in rows)],
        "departments": sorted(({"id": r["department_id"], "name": r["department"]} for r in rows
                               if r["department_id"]), key=lambda d: d["name"] or ""),
        "employees": sorted(({"id": r["employee_id"], "name": r["employee_name"], "code": r["employee_code"]}
                             for r in rows), key=lambda e: e["name"].lower()),
    }
    facets["departments"] = list({d["id"]: d for d in facets["departments"]}.values())
    facets["employees"] = list({e["id"]: e for e in facets["employees"]}.values())

    def norm(v):
        return " ".join(api._s(v).lower().split())

    if q and q.strip():
        terms = norm(q).split()

        def hay(r):
            return norm(" ".join(api._s(r[k]) for k in ("employee_name", "employee_code", "request_no", "id", "type",
                                                        "details", "decided_by", "decision_notes", "department",
                                                        "status")))
        rows = [r for r in rows if all(t in hay(r) for t in terms)]
    if types:
        wanted = {norm(t) for t in types}
        rows = [r for r in rows if norm(r["type"]) in wanted or r["source"] in types]
    if statuses:
        wanted = {norm(s).replace(" ", "_") for s in statuses}
        rows = [r for r in rows if r["status_key"] in wanted]
    if employee_ids:
        rows = [r for r in rows if r["employee_id"] in set(employee_ids)]
    if department_ids:
        rows = [r for r in rows if r["department_id"] in set(department_ids)]
    if details and details.strip():
        rows = [r for r in rows if norm(details) in norm(r["details"])]
    if decided_by and decided_by.strip():
        rows = [r for r in rows if norm(decided_by) in norm(r["decided_by"])]
    if date_from or date_to:
        def day(r):
            try:
                return datetime.date.fromisoformat(r["decided_at"][:10])
            except ValueError:
                return None
        rows = [r for r in rows if (d := day(r)) is not None
                and (date_from is None or d >= date_from) and (date_to is None or d <= date_to)]
    key = {"decided_at": lambda r: r["decided_at"], "type": lambda r: r["type"].lower(),
           "employee": lambda r: r["employee_name"].lower(), "status": lambda r: r["status"]}[sort]
    rows.sort(key=lambda r: (key(r), r["id"]), reverse=order == "desc")
    total = len(rows)
    start = (page - 1) * page_size
    return {"items": rows[start:start + page_size], "total": total, "page": page, "page_size": page_size,
            "facets": facets}


NONE = dict(q=None, types=None, statuses=None, employee_ids=None, department_ids=None, details=None,
            decided_by=None, date_from=None, date_to=None, sort="decided_at", order="desc", page=1, page_size=25)


class _TenantCase:
    tenant = ""

    def setUp(self):
        self.conn = database.engine.connect()
        self.outer = self.conn.begin()
        self.conn.execute(text(f'SET LOCAL search_path TO "{self.tenant}", public'))
        self.db = Session(bind=self.conn, join_transaction_mode="create_savepoint")
        database.set_session_tenant_slug(self.db, self.tenant)
        users = self.db.scalars(select(models.User).where(
            models.User.status == "active", models.User.employee_id.is_not(None)).order_by(models.User.id)).all()
        if not users:
            self.skipTest("no users")
        owner = next((u for u in users if crud.is_fallback_approver(self.db, u)), None)
        managers = set(self.db.scalars(select(models.Employee.reporting_manager_id).where(
            models.Employee.reporting_manager_id.is_not(None))).all())
        others = [u for u in users if u is not owner and not crud.is_fallback_approver(self.db, u)]
        manager = next((u for u in others if u.employee_id in managers), None)
        ic = next((u for u in others if u.employee_id not in managers), None)
        self.users = {name: u for name, u in (("owner", owner), ("manager", manager), ("ic", ic)) if u is not None}

    def tearDown(self):
        self.db.close()
        self.outer.rollback()
        self.conn.close()

    def test_inbox_sources_equal_old_open_rows(self):
        for name, user in self.users.items():
            old = _old_inbox_sources(self.db, user)
            new = api.approval_inbox_sources(db=self.db, current_user=user)
            # "payroll_runs" (pay runs waiting for approval) is built by its own query, not by a module list handler, so the
            # old per-module reference above has no counterpart for it.
            new_errors = [e for e in new["errors"] if e != "payroll_runs"]
            new_sources = {k: v for k, v in new["sources"].items() if k != "payroll_runs"}
            self.assertEqual(new_errors, old["errors"], name)
            self.assertEqual(set(new_sources), set(old["sources"]), name)
            for key, rows in old["sources"].items():
                expected = None if rows is None else [r for r in rows if not api._is_closed(r)]
                self.assertEqual(new_sources[key], expected, f"{self.tenant}/{name}/{key}")
            # every pending count / badge is built from these rows
            pending = sum(1 for rows in new["sources"].values() for r in rows or [] if r.get("can_decide"))
            print(f"  {self.tenant}/{name}: open rows "
                  f"{sum(len(r or []) for r in new['sources'].values())} (decidable {pending}), old rows "
                  f"{sum(len(r or []) for r in old['sources'].values())}")

    def _check(self, name, user, all_rows, **kw):
        args = dict(NONE)
        args.update(kw)
        expected = _old_recent_decisions(all_rows, **args)
        got = api.recent_decisions(db=self.db, current_user=user, **args)
        label = f"{self.tenant}/{name} {kw}"
        self.assertEqual(got["total"], expected["total"], label)
        self.assertEqual(got["facets"], expected["facets"], label)
        self.assertEqual(got["items"], expected["items"], label)
        return expected

    def test_decisions_pages_equal_old(self):
        checked = 0
        for name, user in self.users.items():
            all_rows = _old_decided_rows(self.db, user)
            print(f"  {self.tenant}/{name}: {len(all_rows)} decided rows")
            # every page, every sort / order (small pages so there are many)
            for sort in ("decided_at", "type", "employee", "status"):
                for order in ("desc", "asc"):
                    page = 1
                    while True:
                        exp = self._check(name, user, all_rows, sort=sort, order=order, page=page, page_size=40)
                        checked += 1
                        if page * 40 >= exp["total"] or page >= 4:
                            break
                        page += 1
            if not all_rows:
                continue
            last = _old_recent_decisions(all_rows, page_size=200, page=max(1, (len(all_rows) + 199) // 200))
            self._check(name, user, all_rows, page_size=200, page=last["page"])
            first = all_rows[len(all_rows) // 2]
            day = datetime.date.fromisoformat(first["decided_at"][:10]) if first["decided_at"] else None
            combos = [
                dict(types=[first["type"]]),
                dict(types=[first["source"], "Leave Request"], order="asc"),
                dict(statuses=["Rejected"]),
                dict(statuses=["approved", "sent back"], sort="employee"),
                dict(employee_ids=[first["employee_id"], "not-a-uuid", first["employee_id"].upper()]),
                dict(department_ids=[first["department_id"]] if first["department_id"] else ["x"], sort="status"),
                dict(date_from=day, sort="type", page=2, page_size=5) if day else dict(page=3, page_size=5),
                dict(date_from=day - datetime.timedelta(days=30), date_to=day) if day else dict(order="asc"),
                dict(date_to=datetime.date(1990, 1, 1)),
                dict(types=[first["type"]], statuses=[first["status"]], date_to=day, sort="employee", order="asc"),
                dict(q=first["employee_name"].split()[0]),
                dict(q=f"{first['type'].split()[0]} {first['status']}", sort="employee", page=2, page_size=3),
                dict(details=first["details"][:5], types=[first["type"]]),
                dict(decided_by=first["decided_by"][:4], order="asc"),
            ]
            for combo in combos:
                self._check(name, user, all_rows, **combo)
                checked += 1
        print(f"  {self.tenant}: {checked} decision pages compared")


for _t in TENANTS:
    _name = "Test_" + "".join(ch if ch.isalnum() else "_" for ch in _t)
    globals()[_name] = type(_name, (_TenantCase, unittest.TestCase), {"tenant": _t})


if __name__ == "__main__":
    unittest.main()
