"""PERF-06: the unified Approvals inbox's ten source lists in ONE request.

The app's inbox (topbar badge, dashboards' "Pending Approvals", the
Approvals screen) used to fetch ten list endpoints separately on every
login. This endpoint returns the same ten lists together. Each source is
produced by calling that endpoint's own handler with the arguments FastAPI
would pass it -- so visibility scoping, payroll scope and serialization are
exactly the same -- behind the same per-module "enabled" gate its router
applies. A source the caller may not see (403) or whose module is disabled
(404) is returned as null; a source that fails unexpectedly is listed in
`errors` (the app then warns that the inbox may be incomplete) instead of
failing the whole inbox.

Performance & Scalability Guide (never load a whole table): both endpoints
narrow each handler's query in SQL through crud.list_query_refiner --
/inbox-sources asks only for rows that are still open, /decisions only for
the decided rows the requested page needs, with COUNT / GROUP BY queries
for the total and the filter facets.
"""

import datetime
import logging
import uuid
from typing import NamedTuple

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from pydantic import TypeAdapter
from sqlalchemy import Date, and_, case, cast, false, func, not_, or_, select, text
from sqlalchemy.orm import Session

from .. import crud, models
from ..database import get_db
from ..deps import get_current_user, get_payroll_scope
from . import assets, attendance, employees, leave, leave_withdrawals, payroll, recruitment, travel, work

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/approvals", tags=["approvals"])

# key -> (approval doctype, requester field) -- exactly what each module's
# decide endpoint passes to crud.can_decide_request_configurable.
_DECISION = {
    "regularizations": ("attendance_regularization", "employee_id"),
    "leave_requests": ("leave_request", "employee_id"),
    "leave_withdrawals": ("leave_withdrawal", "employee_id"),
    "travel_requests": ("travel_request", "employee_id"),
    "expense_reports": ("expense_claim", "employee_id"),
    "overtime_requests": ("overtime_request", "employee_id"),
    "asset_requests": ("asset_request", "employee_id"),
    "salary_revisions": ("salary_revision_request", "employee_id"),
    "reimbursements": ("expense_claim", "employee_id"),
    "hiring_requisitions": ("hiring_requisition", "requested_by"),
    "exit_requests": ("exit_request", "employee_id"),
}
_CLOSED = {"approved", "rejected", "cancelled", "withdrawn", "completed", "closed", "paid"}

# key -> (module toggle or None, list handler, needs payroll scope)
_SOURCES = {
    "regularizations": ("attendance", attendance.list_regularizations, False),
    "leave_requests": ("leave", leave.list_leave_requests, False),
    "leave_withdrawals": ("leave", leave_withdrawals.list_leave_withdrawals, False),
    "travel_requests": ("travel", travel.list_travel_requests, False),
    "expense_reports": ("travel", travel.list_expense_reports, False),
    "overtime_requests": ("work", work.list_overtime_requests, False),
    "asset_requests": ("assets", assets.list_asset_requests, False),
    "salary_revisions": ("payroll", payroll.list_salary_revision_requests, True),
    "reimbursements": ("payroll", payroll.list_reimbursements, True),
    "hiring_requisitions": ("recruitment", recruitment.list_hiring_requisitions, False),
    "exit_requests": (None, employees.list_exit_request_records, False),
}


class _Cols(NamedTuple):
    """Where each source's serialized fields come from, for SQL filters /
    ordering on the handler's own query (see each module's *_out)."""
    model: type
    requester: str                # model attribute behind _DECISION's requester field
    stamps: tuple[str, ...]       # timestamptz attributes of the _decision_date chain, in order
    day: str | None = None        # the chain's date column (None: the chain ends in "")
    derived_day: bool = False     # the chain's date is computed in Python, not a column


_COLS = {
    # serialized decided_at <- attendance_regularizations.decided_at, then attendance_date
    "regularizations": _Cols(models.AttendanceRegularization, "employee_id", ("decided_at",), "attendance_date"),
    # LeaveRequestOut.decided_at = approved_at
    "leave_requests": _Cols(models.LeaveRequest, "employee_id", ("approved_at",), "from_date"),
    # LeaveWithdrawalOut.from_date is min(from_date) of the leave's legs
    "leave_withdrawals": _Cols(models.LeaveWithdrawal, "employee_id", ("decided_at",), derived_day=True),
    "travel_requests": _Cols(models.TravelRequestModel, "employee_id",
                             ("decided_at", "submitted_at", "created_at"), "from_date"),
    "expense_reports": _Cols(models.ExpenseClaim, "employee_id", ("decided_at", "submitted_at"), "claim_date"),
    "overtime_requests": _Cols(models.OvertimeRequest, "employee_id", ("decided_at",), "work_date"),
    "asset_requests": _Cols(models.AssetRequestModel, "employee_id", ("decided_at",)),
    "salary_revisions": _Cols(models.SalaryRevisionRequest, "employee_id", ("decided_at",)),
    # ReimbursementOut.expense_date = claim_date
    "reimbursements": _Cols(models.ExpenseClaim, "employee_id", ("decided_at",), "claim_date"),
    "hiring_requisitions": _Cols(models.HiringRequisition, "requested_by", ("decided_at",)),
    "exit_requests": _Cols(models.ExitRequestModel, "employee_id", ("decided_at",), "resignation_date"),
}
# The SQL ordering below reproduces the string order of the serialized
# "...Z" timestamps, which needs timezone-aware columns.
assert all(getattr(c.model, a).expression.type.timezone for c in _COLS.values() for a in c.stamps)


def _response_model(handler):
    """The response_model FastAPI serializes this handler's result with."""
    for mod in (assets, attendance, employees, leave, leave_withdrawals, payroll, recruitment, travel, work):
        for route in mod.router.routes:
            if getattr(route, "endpoint", None) is handler:
                return route.response_model
    return None


_ADAPTERS = {key: TypeAdapter(_response_model(h)) for key, (_m, h, _p) in _SOURCES.items()}


def _norm_status(col):
    """SQL twin of str(status).lower().replace(" ", "_")."""
    return func.replace(func.lower(col), " ", "_")


def _is_closed(item: dict) -> bool:
    return str(item.get("status") or "").lower().replace(" ", "_") in _CLOSED


def _call_handler(key: str, db: Session, user: models.User, scope_box: dict, refine=None) -> list[dict]:
    """The module's list handler, called as FastAPI would (no limit), its
    query narrowed by `refine` (crud.list_query_refiner), serialized with
    its response_model. Raises whatever the handler raises."""
    _module, handler, needs_scope = _SOURCES[key]
    kwargs = {"limit": None, "offset": 0, "db": db, "current_user": user}
    if handler in (attendance.list_regularizations, leave.list_leave_requests, travel.list_travel_requests,
                   leave_withdrawals.list_leave_withdrawals):
        kwargs["status"] = None
    if needs_scope:
        if "scope" not in scope_box:
            scope_box["scope"] = get_payroll_scope(user, db)
        kwargs["scope"] = scope_box["scope"]
    if refine is None:
        rows = handler(**kwargs)
    else:
        with crud.list_query_refiner(_COLS[key].model, refine):
            rows = handler(**kwargs)
    return jsonable_encoder(
        _ADAPTERS[key].dump_python(_ADAPTERS[key].validate_python(rows, from_attributes=True), mode="json")
    )


class _Relevance:
    """Who an inbox row concerns. The inbox shows a request only to the
    people in its approval path: the requester, whoever can decide it now,
    whoever already decided / acted on it, and managers above the requester
    in the reporting chain. Company-wide approvers (Organization Owner,
    Approvals Approve/Admin, RBAC admins) see everything. Other employees
    -- even ones whose module list shows the record -- don't get it in
    their approvals."""

    def __init__(self, db: Session, user: models.User):
        self.db, self.user = db, user
        self.me = user.employee_id
        self.sees_all = crud.is_fallback_approver(db, user)
        self._subtree: set | None = None
        self._acted: set | None = None

    def _reports(self) -> set:
        if self._subtree is None:
            self._subtree = (crud._reporting_subtree_ids(self.db, self.me, self.user.company_id)
                             if self.me else set())
        return self._subtree

    def _acted_query(self):
        return (select(models.ApprovalRequest.document_id)
                .join(models.ApprovalAction, models.ApprovalAction.request_id == models.ApprovalRequest.id)
                .where(models.ApprovalRequest.company_id == self.user.company_id,
                       models.ApprovalAction.actor_id == self.user.id))

    def _acted_on(self) -> set:
        if self._acted is None:
            self._acted = set(self.db.scalars(self._acted_query()).all())
        return self._acted

    def keep(self, item: dict, requester_field: str) -> bool:
        if self.sees_all or item.get("can_decide"):
            return True
        me = str(self.me) if self.me else None
        requester = item.get(requester_field)
        if me and str(requester) == me:
            return True
        if me and any(str(item.get(f)) == me for f in ("approver_id", "approved_by", "decided_by")):
            return True
        try:
            if requester is not None and uuid.UUID(str(requester)) in self._reports():
                return True
            return item.get("id") is not None and uuid.UUID(str(item["id"])) in self._acted_on()
        except (TypeError, ValueError):
            return False

    def sql(self, cols: _Cols):
        """keep() for a DECIDED row (can_decide is false) that is not the
        caller's own, as a WHERE clause; None = no restriction."""
        if self.sees_all:
            return None
        model = cols.model
        clauses = [model.id.in_(self._acted_query())]
        if self.me:
            clauses.append(model.approver_id == self.me)
        if self._reports():
            clauses.append(getattr(model, cols.requester).in_(list(self._reports())))
        return or_(*clauses)


@router.get("/inbox-sources")
def approval_inbox_sources(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
) -> dict:
    """Each source lists the requests still OPEN (status not approved /
    rejected / cancelled / withdrawn / completed / closed / paid) that
    concern the caller -- decided history is not loaded here; Recent
    Decisions has its own paged endpoint (/decisions). Each row also carries
    `can_decide`: whether the caller may approve or reject it right now
    (same rule as that module's decide endpoint, including configurable
    multi-step workflows; always false for the caller's own requests)."""
    scope_box: dict = {}
    sources: dict[str, list | None] = {}
    errors: list[str] = []
    leave_grant = None
    crud.prime_custom_workflow_memo(db, current_user.company_id, (d for d, _f in _DECISION.values()))
    relevance = _Relevance(db, current_user)
    for key, (module, _handler, _needs_scope) in _SOURCES.items():
        if module is not None and not crud.is_module_enabled(db, current_user.company_id, module):
            sources[key] = None
            continue
        status_col = _COLS[key].model.status
        try:
            # Only still-open rows, filtered in SQL (Performance Guide s1).
            items = _call_handler(key, db, current_user, scope_box, lambda q, c=status_col: q.where(
                or_(c.is_(None), _norm_status(c).not_in(sorted(_CLOSED)))))
            # Exactly the same open test in Python (statuses are stored
            # normalised, so this never drops a row the SQL kept).
            items = [i for i in items if not (isinstance(i, dict) and _is_closed(i))]
            doctype, requester_field = _DECISION[key]
            crud.prime_approval_requests(db, current_user.company_id, [
                (doctype, uuid.UUID(str(i["id"]))) for i in items
                if isinstance(i, dict) and i.get("id") is not None
            ])
            for item in items:
                if not isinstance(item, dict):
                    continue
                requester = item.get(requester_field)
                if requester is None or item.get("id") is None:
                    item["can_decide"] = False
                    continue
                requester_id = uuid.UUID(str(requester))
                if key in ("leave_requests", "leave_withdrawals") and requester_id != current_user.employee_id:
                    # leave.py (N-07): an org-wide leave administrator also
                    # decides; a granular approve/reject action alone doesn't.
                    if leave_grant is None:
                        from .. import leave_policy

                        leave_grant = leave_policy.is_leave_admin(db, current_user)
                    # Same rule as leave.py: the grant only shortcuts the
                    # default flow, never a configured chain's active step.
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
        except Exception:  # noqa: BLE001 -- one bad source must not blank the inbox
            logger.exception("approval inbox source %s failed", key)
            db.rollback()
            sources[key] = []
            errors.append(key)
    # Interview invitations no longer need an accept/reject inbox row: new
    # interviews are round-based (Recruitment > Job Opening > Interview
    # Rounds, see recruitment_workflow.py's round-management section) and
    # notify interviewers directly with no decision to make here. Any
    # still-open legacy invite-flow interview remains answerable from its
    # own Interview card in Recruitment (rw.respond_to_invitation), just not
    # surfaced in this combined inbox.
    # Pay runs waiting for approval. Kept out of _SOURCES on purpose: a run has
    # its own approval flow (two-person rule, comment, totals review) on the
    # Payroll screen, so the inbox only lists it and links there. A failure
    # here never hides the other requests.
    if not crud.is_module_enabled(db, current_user.company_id, "payroll"):
        sources["payroll_runs"] = None
    else:
        try:
            sources["payroll_runs"] = _pending_payroll_runs(db, current_user)
        except Exception:  # noqa: BLE001
            logger.exception("approval inbox: payroll runs failed")
            errors.append("payroll_runs")
    return {"sources": sources, "errors": errors}


def _pending_payroll_runs(db: Session, user: models.User) -> list[dict]:
    """Runs sent for approval (review_state pending_approval) that concern the
    caller: the approver they were sent to, anyone who may approve payroll,
    and whoever prepared them. At most the 12 newest open runs are looked at
    (a company has one run a month)."""
    from .. import payroll_period, payroll_workspace as pw

    runs = list(db.scalars(
        select(models.PayrollRun)
        .where(models.PayrollRun.company_id == user.company_id,
               models.PayrollRun.status == payroll_period.RUN_GENERATED)
        .order_by(models.PayrollRun.period_year.desc(), models.PayrollRun.period_month.desc())
        .limit(12)))
    out: list[dict] = []
    for r in pw.enrich_runs(db, runs, user):
        if r.review_state != "pending_approval":
            continue
        mine = r.pending_approver_id == user.id or r.submitted_by == user.id
        if not (mine or r.can_approve):
            continue
        out.append({
            "id": str(r.id), "run_no": r.run_no, "period_label": r.period_label,
            "slip_count": r.slip_count, "net_total": r.net_total,
            "employee_name": r.submitted_by_name or r.generated_by_name,
            "submitted_at": r.submitted_at.isoformat() if r.submitted_at else None,
            "pending_approver_name": r.pending_approver_name,
            "status": "pending", "can_decide": bool(r.can_approve),
        })
    return out


# ── Recent Decisions: search, filters, pagination ───────────────────────────

_TYPE_LABEL = {
    "regularizations": "Attendance Regularization", "leave_requests": "Leave Request",
    "leave_withdrawals": "Leave Withdrawal", "travel_requests": "Travel Request",
    "expense_reports": "Expense Report", "overtime_requests": "Overtime Request",
    "asset_requests": "Asset Request", "salary_revisions": "Salary Revision",
    "reimbursements": "Reimbursement", "hiring_requisitions": "Hiring Requisition",
    "exit_requests": "Exit Request",
}
_DECIDED = {"approved": "Approved", "rejected": "Rejected", "sent_back": "Sent Back"}


def _s(v) -> str:
    return "" if v is None else str(v)


def _norm(v) -> str:
    return " ".join(_s(v).lower().split())


def _detail(key: str, j: dict) -> str:
    """Same "Details" text the Approvals screen has always shown."""
    if key == "regularizations":
        return f"{_s(j.get('attendance_date'))} · {j.get('reason') or '—'}"
    if key in ("leave_requests", "leave_withdrawals"):
        return f"{j.get('leave_type_name') or 'Leave'} · {_s(j.get('from_date'))}" + (
            f" → {_s(j.get('to_date'))}" if j.get("to_date") and j.get("to_date") != j.get("from_date") else "")
    if key == "travel_requests":
        return f"{j.get('destination') or '—'} · {_s(j.get('from_date'))} → {_s(j.get('to_date'))}"
    if key == "expense_reports":
        return f"{j.get('reference') or '—'} · {_s(j.get('claim_date'))}"
    if key == "reimbursements":
        return f"{_s(j.get('category'))} · ₹{_s(j.get('amount'))} · {_s(j.get('expense_date'))}"
    if key == "overtime_requests":
        return f"{_s(j.get('work_date'))} · {_s(j.get('hours'))} hrs"
    if key == "asset_requests":
        return f"{(j.get('asset_type') or '').strip() or 'Type not specified'} · {j.get('justification') or '—'}"
    if key == "salary_revisions":
        return f"Current ₹{j.get('current_ctc') or '—'} → Proposed ₹{j.get('proposed_ctc') or '—'}"
    if key == "hiring_requisitions":
        return f"{_s(j.get('positions_count'))}x {_s(j.get('designation_title'))}"
    if key == "exit_requests":
        return f"Resigning {_s(j.get('resignation_date'))}"
    return ""


def _request_no(key: str, j: dict) -> str:
    """The human request ID when the module has one (HR-TR-…, HR-EXP-…)."""
    return _s(j.get("request_no") or j.get("series") or j.get("claim_no") or j.get("code") or "")


def _decision_date(j: dict) -> str:
    """When it was decided; migrated / older rows without decided_at fall
    back to their other timestamps so they still sort and filter."""
    for k in ("decided_at", "approved_at", "updated_at", "submitted_at", "created_at",
              "from_date", "attendance_date", "work_date", "claim_date", "expense_date", "resignation_date"):
        if j.get(k):
            return _s(j[k])
    return ""


def _decided_items(key: str, items: list, user: models.User, relevance: "_Relevance | None") -> list[tuple]:
    """The decided, not-own (and, given `relevance`, relevant) rows of one
    source, in source order."""
    requester_field = _DECISION[key][1]
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        status = _s(item.get("status")).lower().replace(" ", "_")
        if status not in _DECIDED or item.get(requester_field) is None:
            continue
        item["can_decide"] = False
        if str(item.get(requester_field)) == _s(user.employee_id):
            continue  # the viewer's own requests aren't "decisions" for them
        if relevance is None or relevance.keep(item, requester_field):
            out.append((key, item))
    return out


def _normalise(db: Session, raw: list[tuple]) -> list[dict]:
    """(source key, serialized row) pairs -> the Recent Decisions row shape."""
    # one bulk lookup for names / codes / departments / approvers
    ids: set[uuid.UUID] = set()
    for key, j in raw:
        for f in (_DECISION[key][1], "approver_id", "approved_by", "decided_by"):
            try:
                if j.get(f):
                    ids.add(uuid.UUID(str(j[f])))
            except (TypeError, ValueError):
                pass
    emps = {e.id: e for e in db.scalars(select(models.Employee).where(models.Employee.id.in_(ids)))} if ids else {}
    depts = {d.id: d.name for d in db.scalars(select(models.Department).where(
        models.Department.id.in_({e.department_id for e in emps.values() if e.department_id})))} if emps else {}

    def emp_of(v):
        try:
            return emps.get(uuid.UUID(str(v))) if v else None
        except (TypeError, ValueError):
            return None

    out = []
    for key, j in raw:
        req = emp_of(j.get(_DECISION[key][1]))
        approver = emp_of(j.get("approver_id") or j.get("approved_by") or j.get("decided_by"))
        approver_name = j.get("approver_name") or (crud._full_name(approver) if approver else None) or "—"
        status = _s(j.get("status")).lower().replace(" ", "_")
        out.append({
            "id": _s(j.get("id")),
            "source": key,
            "type": _TYPE_LABEL[key],
            "request_no": _request_no(key, j),
            "employee_id": _s(j.get(_DECISION[key][1])),
            "employee_name": (crud._full_name(req) if req else None) or j.get("employee_name") or "—",
            "employee_code": req.employee_code if req else None,
            "department_id": _s(req.department_id) if req and req.department_id else None,
            "department": depts.get(req.department_id) if req and req.department_id else None,
            "details": _detail(key, j),
            "status": _DECIDED[status],
            "status_key": status,
            "decided_by": approver_name,
            "decided_by_manager_type": j.get("decided_by_manager_type"),
            "decision_notes": j.get("decision_notes"),
            "decided_at": _decision_date(j),
        })
    return out


def _decided_rows(db: Session, user: models.User) -> list[dict]:
    """Every decided request the caller may see in their approvals (same
    sources, scoping and relevance rule as /inbox-sources), minus their own,
    normalised to one row shape. Loads every row -- only the fallback of
    recent_decisions (see _sql_decisions_ok)."""
    scope_box: dict = {}
    relevance = _Relevance(db, user)
    raw: list[tuple[str, dict]] = []
    for key, (module, _handler, _needs_scope) in _SOURCES.items():
        if module is not None and not crud.is_module_enabled(db, user.company_id, module):
            continue
        try:
            items = _call_handler(key, db, user, scope_box)
        except HTTPException:
            continue
        except Exception:  # noqa: BLE001 -- one bad source must not blank the list
            logger.exception("recent decisions source %s failed", key)
            db.rollback()
            continue
        raw += _decided_items(key, items, user, relevance)
    return _normalise(db, raw)


def _facets_from_rows(rows: list[dict]) -> dict:
    facets = {
        "types": sorted({r["type"] for r in rows}),
        "statuses": [s for s in _DECIDED.values() if any(r["status"] == s for r in rows)],
        "departments": sorted(({"id": r["department_id"], "name": r["department"]} for r in rows
                               if r["department_id"]), key=lambda d: d["name"] or ""),
        "employees": sorted(({"id": r["employee_id"], "name": r["employee_name"], "code": r["employee_code"]}
                             for r in rows), key=lambda e: e["name"].lower()),
    }
    facets["departments"] = list({d["id"]: d for d in facets["departments"]}.values())
    facets["employees"] = list({e["id"]: e for e in facets["employees"]}.values())
    return facets


class _Filters(NamedTuple):
    q: str | None
    types: list[str] | None
    statuses: list[str] | None
    employee_ids: list[str] | None
    department_ids: list[str] | None
    details: str | None
    decided_by: str | None
    date_from: datetime.date | None
    date_to: datetime.date | None

    def text_search(self) -> bool:
        return any(v and v.strip() for v in (self.q, self.details, self.decided_by))

    def wants(self, key: str) -> bool:
        return not self.types or _norm(_TYPE_LABEL[key]) in {_norm(t) for t in self.types} or key in self.types


def _row_day(r: dict) -> datetime.date | None:
    try:
        return datetime.date.fromisoformat(r["decided_at"][:10])
    except ValueError:
        return None


def _apply_filters(rows: list[dict], f: _Filters) -> list[dict]:
    """Every filter, in memory (exact reference semantics)."""
    if f.q and f.q.strip():
        terms = _norm(f.q).split()

        def hay(r):
            return _norm(" ".join(_s(r[k]) for k in ("employee_name", "employee_code", "request_no", "id", "type",
                                                     "details", "decided_by", "decision_notes", "department",
                                                     "status")))
        rows = [r for r in rows if all(t in hay(r) for t in terms)]
    if f.types:
        wanted = {_norm(t) for t in f.types}
        rows = [r for r in rows if _norm(r["type"]) in wanted or r["source"] in f.types]
    if f.statuses:
        wanted = {_norm(s).replace(" ", "_") for s in f.statuses}
        rows = [r for r in rows if r["status_key"] in wanted]
    if f.employee_ids:
        rows = [r for r in rows if r["employee_id"] in set(f.employee_ids)]
    if f.department_ids:
        rows = [r for r in rows if r["department_id"] in set(f.department_ids)]
    if f.details and f.details.strip():
        rows = [r for r in rows if _norm(f.details) in _norm(r["details"])]
    if f.decided_by and f.decided_by.strip():
        rows = [r for r in rows if _norm(f.decided_by) in _norm(r["decided_by"])]
    if f.date_from or f.date_to:
        rows = [r for r in rows if (d := _row_day(r)) is not None
                and (f.date_from is None or d >= f.date_from) and (f.date_to is None or d <= f.date_to)]
    return rows


def _sort_rows(rows: list[dict], sort: str, order: str) -> list[dict]:
    key = {"decided_at": lambda r: r["decided_at"], "type": lambda r: r["type"].lower(),
           "employee": lambda r: r["employee_name"].lower(), "status": lambda r: r["status"]}[sort]
    return sorted(rows, key=lambda r: (key(r), r["id"]), reverse=order == "desc")


# -- the same, in SQL --------------------------------------------------------

# Session time zones whose timestamptz values serialize with a "Z" suffix --
# the string order _sort_rows uses is reproduced in SQL for those only.
_UTC_ZONES = {"utc", "etc/utc", "uct", "etc/uct", "gmt", "etc/gmt", "gmt0", "etc/gmt0", "gmt+0", "gmt-0",
              "etc/gmt+0", "etc/gmt-0", "greenwich", "etc/greenwich", "universal", "etc/universal",
              "zulu", "etc/zulu"}


class _FallBack(Exception):
    """The SQL path can't reproduce the reference result exactly here."""


def _uuids(values: list[str]) -> list[uuid.UUID]:
    """The values that can equal str(some uuid) (what the in-memory filter
    compares against)."""
    out = []
    for v in values:
        try:
            u = uuid.UUID(v)
        except (TypeError, ValueError, AttributeError):
            continue
        if str(u) == v:
            out.append(u)
    return out


def _stamp(c: _Cols):
    cols = [getattr(c.model, a) for a in c.stamps]
    return cols[0] if len(cols) == 1 else func.coalesce(*cols)


def _day(c: _Cols):
    """Date part of the serialized decided_at (session time zone = the
    serialized one)."""
    d = cast(_stamp(c), Date)
    return func.coalesce(d, getattr(c.model, c.day)) if c.day else d


def _unkeyed(c: _Cols):
    """Rows whose decided_at text comes from a Python-computed field: they
    are fetched in full (rare: a decided row always gets decided_at)."""
    return _stamp(c).is_(None) if c.derived_day else None


def _decided_at_order(c: _Cols) -> list:
    """ORDER BY equal to sorting the serialized decided_at strings: ""
    first, then by day, a bare date before any time that day, then by
    second, a fractional second (".ffffffZ") before a whole one ("Z")."""
    ts = _stamp(c)
    has_ts = case((ts.is_not(None), 1), else_=0)
    nonempty = case((ts.is_not(None), 1), (getattr(c.model, c.day).is_not(None), 1), else_=0) if c.day else has_ts
    sec = func.date_trunc("second", ts)
    return [nonempty, _day(c), has_ts, sec, case((ts == sec, 1), else_=0), ts]


def _sql_filters(c: _Cols, f: _Filters) -> list:
    """_apply_filters minus the text searches, as WHERE clauses (exact)."""
    model, req = c.model, getattr(c.model, c.requester)
    where = []
    if f.statuses:
        where.append(_norm_status(model.status).in_(sorted({_norm(s).replace(" ", "_") for s in f.statuses})))
    if f.employee_ids:
        ids = _uuids(f.employee_ids)
        where.append(req.in_(ids) if ids else false())
    if f.department_ids:
        ids = _uuids(f.department_ids)
        where.append(req.in_(select(models.Employee.id).where(models.Employee.department_id.in_(ids)))
                     if ids else false())
    if f.date_from or f.date_to:
        day = _day(c)
        cond = and_(day.is_not(None), *([day >= f.date_from] if f.date_from else []),
                    *([day <= f.date_to] if f.date_to else []))
        un = _unkeyed(c)
        where.append(or_(un, cond) if un is not None else cond)  # unkeyed: filtered in Python
    return where


def _sql_order(c: _Cols, sort: str, ranks: dict) -> list:
    model = c.model
    if sort == "decided_at":
        keys = _decided_at_order(c)
    elif sort == "status":  # "Approved" < "Rejected" < "Sent Back"
        st = _norm_status(model.status)
        keys = [case((st == "approved", 0), (st == "rejected", 1), else_=2)]
    elif sort == "employee":  # rank of employee_name.lower(), computed in Python
        keys = [case(ranks, value=getattr(model, c.requester), else_=-1)] if ranks else []
    else:  # "type": one label per source
        keys = []
    return keys + [model.id]


def _count(db: Session, q) -> int:
    return int(db.scalar(select(func.count()).select_from(q.order_by(None).subquery())) or 0)


def _sql_decisions(db: Session, user: models.User, f: _Filters, sort: str, order: str,
                   page: int, page_size: int) -> dict:
    """recent_decisions with every source narrowed in SQL: per source the
    top page*page_size rows by the endpoint's own sort (ORDER BY + LIMIT on
    the module handler's scoped query), merged and sliced here; total and
    facets from COUNT / GROUP BY queries. Text searches (q / details /
    decided_by) match the composed row text, so with one of those the
    source's rows matching every OTHER filter are loaded and searched in
    memory. Raises _FallBack where this can't be exact."""
    tz = _s(db.execute(text("SHOW TIME ZONE")).scalar()).lower()
    if tz not in _UTC_ZONES:
        raise _FallBack(f"session time zone {tz}")
    text_mode = f.text_search()
    limit = None if text_mode else page * page_size
    desc = order == "desc"
    scope_box: dict = {}
    relevance = _Relevance(db, user)
    me = user.employee_id
    enabled = [k for k, (module, _h, _p) in _SOURCES.items()
               if module is None or crud.is_module_enabled(db, user.company_id, module)]

    caps: dict[str, dict] = {}
    ranks: dict = {}

    def refiner(key: str, part: str):
        c = _COLS[key]
        req = getattr(c.model, c.requester)
        base_where = [_norm_status(c.model.status).in_(sorted(_DECIDED)), req.is_not(None)]
        if me is not None:
            base_where.append(req != me)
        rel = relevance.sql(c)
        if rel is not None:
            base_where.append(rel)
        cap = caps.setdefault(key, {})

        def refine(q):
            q = q.limit(None).offset(None)
            cap["order"] = list(q._order_by_clauses)  # the handler's own order = source order
            base = q.where(*base_where)
            cap["base"] = base
            if part == "capture" or not f.wants(key):
                return base.where(false())
            filtered = base.where(*_sql_filters(c, f))
            un = _unkeyed(c)
            cap["filtered"], cap["unkeyed"] = filtered, un
            if part == "unkeyed":
                return filtered.where(un)
            if part == "all":
                return filtered
            keyed = filtered.where(not_(un)) if un is not None else filtered
            cap["keyed"] = keyed
            keys = _sql_order(c, sort, ranks)
            return keyed.order_by(None).order_by(*[k.desc() if desc else k.asc() for k in keys]).limit(limit)
        return refine

    def fetch(key: str, part: str) -> list | None:
        try:
            return _call_handler(key, db, user, scope_box, refiner(key, part))
        except HTTPException:
            return None
        except Exception:  # noqa: BLE001 -- one bad source must not blank the list
            logger.exception("recent decisions source %s failed", key)
            db.rollback()
            return None

    fetched: dict[str, list] = {}
    if sort == "employee" and not text_mode:
        # The ranks come from the facet query, which needs each handler's
        # scoped query first.
        for key in enabled:
            if fetch(key, "capture") is None:
                caps.pop(key, None)
    else:
        for key in enabled:
            items = fetch(key, "all" if text_mode else "keyed")
            if items is None:
                caps.pop(key, None)
            else:
                fetched[key] = items
    live = [k for k in enabled if "base" in caps.get(k, {})]

    # Facets: one GROUP BY per source over every decided row it shows.
    groups: dict[str, list] = {}
    for key in live:
        c, cap = _COLS[key], caps[key]
        rn = func.row_number().over(order_by=cap["order"]).label("_inbox_rn")
        sub = cap["base"].order_by(None).add_columns(rn).subquery()
        req_c = sub.c[getattr(c.model, c.requester).expression.name]
        st_c = _norm_status(sub.c[c.model.status.expression.name])
        groups[key] = db.execute(select(req_c, st_c, func.count(), func.min(sub.c._inbox_rn))
                                 .group_by(req_c, st_c)).all()
    first: dict[uuid.UUID, tuple] = {}
    present_status: set = set()
    for idx, key in enumerate(live):
        for req, st, _n, rn in groups[key]:
            present_status.add(st)
            first[req] = min(first.get(req, (idx, rn)), (idx, rn))
    emps = {e.id: e for e in db.scalars(select(models.Employee).where(models.Employee.id.in_(list(first))))} \
        if first else {}
    names = {}
    for req in first:
        e = emps.get(req)
        names[req] = crud._full_name(e) if e is not None else ""
        if not names[req]:
            raise _FallBack("requester without a name")  # name would come from the row itself
    dept_ids = {e.department_id for e in emps.values() if e.department_id}
    depts = {d.id: d.name for d in db.scalars(select(models.Department).where(
        models.Department.id.in_(dept_ids)))} if dept_ids else {}
    dept_first: dict = {}
    for req, pos in first.items():
        dep = emps[req].department_id
        if dep:
            dept_first[dep] = min(dept_first.get(dep, pos), pos)
    facets = {
        "types": sorted({_TYPE_LABEL[k] for k in live if groups[k]}),
        "statuses": [label for st, label in _DECIDED.items() if st in present_status],
        "departments": [{"id": str(d), "name": depts.get(d)}
                        for d in sorted(dept_first, key=lambda d: (depts.get(d) or "", dept_first[d]))],
        "employees": [{"id": str(r), "name": names[r], "code": emps[r].employee_code}
                      for r in sorted(first, key=lambda r: (names[r].lower(), first[r]))],
    }

    if sort == "employee" and not text_mode:
        lowered = sorted({n.lower() for n in names.values()})
        pos = {n: i for i, n in enumerate(lowered)}
        ranks.update({r: pos[n.lower()] for r, n in names.items()})
        for key in live:
            items = fetch(key, "keyed")
            if items is not None:
                fetched[key] = items
        live = [k for k in live if k in fetched]

    raw: list[tuple] = []
    unkeyed_ids: set = set()
    total = 0
    for key in live:
        cap = caps[key]
        raw += _decided_items(key, fetched.get(key, []), user, None)
        if text_mode or not f.wants(key):
            continue
        total += _count(db, cap["keyed"])
        un = cap.get("unkeyed")
        if un is not None and _count(db, cap["filtered"].where(un)):
            extra = fetch(key, "unkeyed")
            for k, item in _decided_items(key, extra or [], user, None):
                raw.append((k, item))
                unkeyed_ids.add((k, _s(item.get("id"))))
    rows = _apply_filters(_normalise(db, raw), f)
    if text_mode:
        total = len(rows)
    else:
        total += sum(1 for r in rows if (r["source"], r["id"]) in unkeyed_ids)
    rows = _sort_rows(rows, sort, order)
    start = (page - 1) * page_size
    return {"items": rows[start:start + page_size], "total": total, "page": page, "page_size": page_size,
            "facets": facets}


@router.get("/decisions")
def recent_decisions(
    q: str | None = Query(default=None, max_length=200),
    types: list[str] | None = Query(default=None),
    statuses: list[str] | None = Query(default=None),
    employee_ids: list[str] | None = Query(default=None),
    department_ids: list[str] | None = Query(default=None),
    details: str | None = Query(default=None, max_length=200),
    decided_by: str | None = Query(default=None, max_length=200),
    date_from: datetime.date | None = None,
    date_to: datetime.date | None = None,
    sort: str = Query(default="decided_at", pattern="^(decided_at|type|employee|status)$"),
    order: str = Query(default="desc", pattern="^(asc|desc)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=200),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
) -> dict:
    """Approvals > Recent Decisions with search + filters + pagination.

    q matches employee name / code, request ID (number or id), request type,
    details, decided-by and decision notes; every filter combines (AND), a
    multi-value filter matches any of its values. Visibility is exactly the
    inbox's (same module handlers, scoping and relevance rule). `facets`
    lists the types / departments / employees present (before filtering)
    for the filter dropdowns. Paged in SQL (see _sql_decisions)."""
    f = _Filters(q, types, statuses, employee_ids, department_ids, details, decided_by, date_from, date_to)
    try:
        return _sql_decisions(db, current_user, f, sort, order, page, page_size)
    except _FallBack as why:
        logger.info("recent decisions: in-memory fallback (%s)", why)
    rows = _decided_rows(db, current_user)
    facets = _facets_from_rows(rows)
    rows = _sort_rows(_apply_filters(rows, f), sort, order)
    start = (page - 1) * page_size
    return {"items": rows[start:start + page_size], "total": len(rows), "page": page, "page_size": page_size,
            "facets": facets}
