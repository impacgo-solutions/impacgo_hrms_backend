"""Payroll redesign: the pay-run workspace's read / preview logic.

Everything here sits ON TOP of the payroll engine (app/payroll_period.py)
and never changes how pay is calculated:

* readiness()            -- pre-run checklist for a period (who will be paid,
                            who is excluded and why, blockers / warnings).
* RunData                -- one run's slips, lines, previous run, holds and
                            per-employee "why" reasons; feeds the run summary
                            (with a net-pay bridge vs the previous run), the
                            register and the payslip compare.
* run_states / enrich_runs -- review state (submitted / sent back ...),
                            maker / checker names and what the CURRENT user
                            may do (can_approve, can_lock ...).
* holds, bank file, statutory dues, activity feed.
* structure_breakup()    -- a structure at a sample CTC (no save).
* assignment_preview()   -- per-employee assignment rows (no save).
* my_pay()               -- the employee's own released pay.

Run activity is read from core_audit_logs (doctype 'payroll_run'): the
lifecycle (payroll_period._audit) already writes generate / approve / lock /
mark_paid / approval_reset there; this module adds submit / send_back /
salary_hold / salary_release / statutory_filed / bank_file.
"""

from __future__ import annotations

import calendar
import csv
import datetime
import io
import re
import uuid
from collections import defaultdict
from types import SimpleNamespace

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session, selectinload

from . import crud, models, statutory_rules, tax_engine
from . import payroll_period as pp

CHANGE_THRESHOLD_PCT = 5.0
RELEASED_STATES = pp.FROZEN_STATES  # locked, paid -- what employees may see
MAX_LISTED = 50  # employees listed per readiness check (count is always exact)
TRIVIAL_REASONS = frozenset({"loan_emi"})
ONE_TIME_CODES = {"OT-PAY"}
ARREAR_CODES = {pp.ARREARS_CODE}
NON_REGULAR_CODES = {pp.ARREARS_CODE, pp.ARREARS_RECOVERY_CODE, "OT-PAY"}

RUN_EVENT_ACTIONS = ("create", "generate", "approval_reset", "submit", "send_back", "approve", "lock",
                     "mark_paid", "salary_hold", "salary_release", "statutory_filed", "bank_file")
_STATE_ACTIONS = ("generate", "approval_reset", "submit", "send_back", "approve")


class WorkspaceError(ValueError):
    """A rule of this module was violated -- routers map it to status_code."""

    def __init__(self, message: str, status_code: int = 409):
        super().__init__(message)
        self.status_code = status_code


# ── small helpers ────────────────────────────────────────────────────────────

def _name(e) -> str:
    return f"{e.first_name} {e.last_name or ''}".strip()


def _money(x) -> float:
    return round(float(x or 0), 2)


def period_label(year: int, month: int) -> str:
    return f"{calendar.month_name[month]} {year}"


def _day(d: datetime.date | None) -> str:
    return f"{d.day} {d.strftime('%b %Y')}" if d else ""


def inr(x: float) -> str:
    """Indian digit grouping, whole rupees: 1234567 -> ₹12,34,567."""
    neg = x < 0
    s = str(int(round(abs(float(x)))))
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        s = ",".join(parts) + "," + tail
    return ("-" if neg else "") + "₹" + s


def _pct(cur: float, prev: float | None) -> float | None:
    if prev is None or abs(prev) < 0.005:
        return None
    return round((cur - prev) / abs(prev) * 100, 1)


def period_run(company_id: uuid.UUID, year: int, month: int) -> SimpleNamespace:
    """A run-shaped object for a period that has no run yet (engine context)."""
    days = calendar.monthrange(year, month)[1]
    return SimpleNamespace(id=None, company_id=company_id, period_year=year, period_month=month,
                           from_date=datetime.date(year, month, 1), to_date=datetime.date(year, month, days),
                           status=None, run_no=None)


def user_names(db: Session, user_ids) -> dict:
    """{user id: display name} (employee name, else full name, else email)."""
    ids = {i for i in user_ids if i}
    if not ids:
        return {}
    rows = db.execute(
        select(models.User.id, models.User.full_name, models.User.email,
               models.Employee.first_name, models.Employee.last_name)
        .outerjoin(models.Employee, models.Employee.id == models.User.employee_id)
        .where(models.User.id.in_(ids))).all()
    out = {}
    for uid, full, email, first, last in rows:
        out[uid] = (f"{first} {last or ''}".strip() if first else None) or full or email
    return out


def _is_owner(db: Session, user: models.User) -> bool:
    from .deps import _OWNER_ROLE_NAME

    role = crud.get_user_primary_role(db, user.id)
    return role is not None and role.name == _OWNER_ROLE_NAME


def can_do(db: Session, user: models.User, action: str) -> bool:
    """Same rule as require_permission_or_action("payroll_process", "payroll",
    action) -- Owner, Edit/Admin on Payroll, or the granular grant."""
    return _is_owner(db, user) or crud.permission_satisfied(db, user, "payroll_process", "payroll", action)


def stat_kind(comp: models.SalaryComponent) -> str | None:
    """'tds' | 'pf' | 'esi' | 'pt' for a statutory line, else None."""
    if comp.component_type == "tax":
        return "tds"
    if comp.component_type not in ("deduction", "benefit"):
        return None
    code = (comp.code or "").upper().replace(" ", "").replace("_", "-")
    name = (comp.name or "").lower()
    if code == "PT" or "professional tax" in name:
        return "pt"
    if comp.calc_type == "stat_esi" or code in ("ESI", "ESIC") or code.startswith(("ESI-", "ESIC-")) \
            or re.search(r"\besic?\b|state\s*insurance", name):
        return "esi"
    if crud._is_statutory_pf_esi(comp):
        return "pf"
    return None


def previous_run(db: Session, company_id: uuid.UUID, year: int, month: int,
                 states=pp.GENERATED_STATES) -> models.PayrollRun | None:
    key = year * 100 + month
    q = select(models.PayrollRun).where(
        models.PayrollRun.company_id == company_id,
        models.PayrollRun.period_year * 100 + models.PayrollRun.period_month < key)
    if states:
        q = q.where(models.PayrollRun.status.in_(tuple(states)))
    return db.scalar(q.order_by(models.PayrollRun.period_year.desc(),
                                models.PayrollRun.period_month.desc()).limit(1))


def _components(db: Session, company_id: uuid.UUID) -> dict:
    return {c.id: c for c in db.scalars(select(models.SalaryComponent).where(
        models.SalaryComponent.company_id == company_id))}


def _is_pf_esi_line(comp) -> bool:
    """A structure line that deducts PF or ESI (any code/calc type used for them)."""
    if comp is None or comp.component_type not in ("deduction", "benefit"):
        return False
    return comp.calc_type in ("stat_pf", "stat_esi") or (comp.code or "").upper() in ("PF", "EPF", "ESI", "ESIC")


def _bank_ok(e) -> bool:
    return bool((e.bank_account_no or "").strip() and (e.bank_ifsc or "").strip())


def _safe(db: Session, fn, default):
    """Runs fn() in a SAVEPOINT; a failure (e.g. the redesign migration not
    applied yet) returns [default] instead of breaking a legacy endpoint."""
    try:
        with db.begin_nested():
            return fn()
    except Exception:  # noqa: BLE001 -- best-effort enrichment only
        return default


# ── run review state, names and per-user abilities ──────────────────────────

def _run_logs(db: Session, run_ids, actions=None) -> dict:
    ids = list(run_ids)
    if not ids:
        return {}
    q = select(models.AuditLog).where(models.AuditLog.doctype == "payroll_run",
                                      models.AuditLog.document_id.in_(ids))
    if actions:
        q = q.where(models.AuditLog.action.in_(actions))
    out: dict = defaultdict(list)
    for log in db.scalars(q.order_by(models.AuditLog.created_at, models.AuditLog.id)):
        out[log.document_id].append(log)
    return out


def _uuid(v):
    try:
        return uuid.UUID(str(v)) if v else None
    except (ValueError, TypeError):
        return None


def review_state(run: models.PayrollRun, logs: list) -> dict:
    """Where the run is in maker-checker review, from its audit trail. The
    backend state machine is unchanged: 'pending_approval' / 'sent_back'
    are sub-states of 'processed'."""
    info = {"review_state": None, "submitted_at": None, "submitted_by": None, "submit_note": None,
            "pending_approver_id": None, "sent_back_at": None, "sent_back_by": None,
            "send_back_comment": None}
    status = run.status
    if status == pp.RUN_DRAFT:
        info["review_state"] = "not_generated"
        return info
    if status in (pp.RUN_PAID, pp.RUN_LOCKED, pp.RUN_APPROVED):
        info["review_state"] = {"paid": "paid", "locked": "locked", "approved": "approved"}[status]
    last_gen = max((i for i, log in enumerate(logs) if log.action == "generate"), default=-1)
    after = logs[last_gen + 1:]
    submit = next((log for log in reversed(after) if log.action == "submit"), None)
    back = next((log for log in reversed(after) if log.action == "send_back"), None)
    if submit is not None:
        ch = submit.changes or {}
        info.update(submitted_at=submit.created_at, submitted_by=submit.user_id, submit_note=ch.get("note") or None,
                    pending_approver_id=_uuid(ch.get("approver_user_id")))
    if status == pp.RUN_GENERATED:
        if back is not None and (submit is None or back.created_at >= submit.created_at):
            ch = back.changes or {}
            info.update(review_state="sent_back", sent_back_at=back.created_at, sent_back_by=back.user_id,
                        send_back_comment=ch.get("comment") or None, pending_approver_id=None)
        elif submit is not None:
            info["review_state"] = "pending_approval"
        else:
            info["review_state"] = "in_review"
    return info


def enrich_runs(db: Session, runs: list, user: models.User) -> list:
    """PayrollRunOut rows with names, review state, headcount / totals and
    the caller's abilities -- a fixed number of queries for any page size."""
    from .schemas import PayrollRunOut

    runs = list(runs)
    if not runs:
        return []
    ids = [r.id for r in runs]
    stats = {rid: (int(n or 0), _money(g), _money(net)) for rid, n, g, net in db.execute(
        select(models.SalarySlip.payroll_run_id, func.count(models.SalarySlip.id),
               func.coalesce(func.sum(models.SalarySlip.gross_pay), 0),
               func.coalesce(func.sum(models.SalarySlip.net_pay), 0))
        .where(models.SalarySlip.payroll_run_id.in_(ids))
        .group_by(models.SalarySlip.payroll_run_id)).all()}
    held = _safe(db, lambda: dict(db.execute(
        select(models.PayrollSalaryHold.payroll_run_id, func.count(models.PayrollSalaryHold.id))
        .where(models.PayrollSalaryHold.payroll_run_id.in_(ids), models.PayrollSalaryHold.released_at.is_(None))
        .group_by(models.PayrollSalaryHold.payroll_run_id)).all()), {})
    logs = _run_logs(db, ids, _STATE_ACTIONS)
    states = {r.id: review_state(r, logs.get(r.id, [])) for r in runs}
    late = {r.id: len(_late_payable_slips(db, r)) for r in runs if r.status == pp.RUN_PAID}
    user_ids = {u for r in runs for u in (r.generated_by, r.approved_by, r.locked_by, r.paid_by)}
    for s in states.values():
        user_ids |= {s["submitted_by"], s["pending_approver_id"], s["sent_back_by"]}
    names = user_names(db, user_ids)
    may_approve, may_edit = can_do(db, user, "approve"), can_do(db, user, "edit")
    may_generate = may_edit or can_do(db, user, "generate")
    need_review = pp.review_required(db, user.company_id)
    out = []
    for r in runs:
        st = states[r.id]
        count, gross, net = stats.get(r.id, (0, 0.0, 0.0))
        generator = r.generated_by
        blocked = None
        if r.status != pp.RUN_GENERATED:
            blocked = {pp.RUN_DRAFT: "Generate the run before approving it."}.get(
                r.status, f"This run is already {r.status}.")
        elif not count:
            blocked = "This run has no payslips to approve."
        elif generator is None:
            blocked = "It is not recorded who generated this run -- regenerate it first."
        elif generator == user.id:
            blocked = "You generated this run; another payroll user must approve it."
        elif not may_approve:
            blocked = "You don't have permission to approve payroll."
        elif need_review and st["review_state"] != "pending_approval":
            blocked = "This company needs the run sent for approval first (Send for approval)."
        row = PayrollRunOut.model_validate(r).model_copy(update={
            "period_label": period_label(r.period_year, r.period_month),
            "generated_by_name": names.get(r.generated_by), "approved_by_name": names.get(r.approved_by),
            "locked_by_name": names.get(r.locked_by), "paid_by_name": names.get(r.paid_by),
            "review_state": st["review_state"], "submitted_at": st["submitted_at"],
            "submitted_by": st["submitted_by"], "submitted_by_name": names.get(st["submitted_by"]),
            "submit_note": st["submit_note"], "pending_approver_id": st["pending_approver_id"],
            "pending_approver_name": names.get(st["pending_approver_id"]),
            "sent_back_at": st["sent_back_at"], "sent_back_by_name": names.get(st["sent_back_by"]),
            "send_back_comment": st["send_back_comment"],
            "slip_count": count, "gross_total": gross, "net_total": net, "held_count": int(held.get(r.id, 0)),
            "late_payable_count": int(late.get(r.id, 0)),
            "can_generate": may_generate and r.status in (pp.RUN_DRAFT, pp.RUN_GENERATED, pp.RUN_APPROVED),
            "can_submit": may_edit and r.status == pp.RUN_GENERATED and count > 0,
            "can_approve": blocked is None,
            "can_send_back": may_approve and r.status in (pp.RUN_GENERATED, pp.RUN_APPROVED),
            "can_lock": may_edit and r.status == pp.RUN_APPROVED and not (need_review and r.generated_by == user.id),
            "can_mark_paid": may_edit and r.status == pp.RUN_LOCKED,
            "approve_blocked_reason": blocked,
        })
        out.append(row)
    return out


def enrich_run(db: Session, run: models.PayrollRun, user: models.User):
    return enrich_runs(db, [run], user)[0]


_APPROVER_CACHE: dict[uuid.UUID, tuple[float, list[dict]]] = {}
_APPROVER_TTL_SECONDS = 60.0


def approvers(db: Session, company_id: uuid.UUID, exclude_user_id: uuid.UUID | None = None,
              limit: int = 200) -> list[dict]:
    """Active users of the company who may approve payroll (Owner, Edit/Admin
    on Payroll or the granular approve grant). The per-user permission check
    is expensive (one rule evaluation per user), and who can approve payroll
    rarely changes, so the full list is cached per company for 60 s; the
    exclusion and limit are applied on every call."""
    import time

    hit = _APPROVER_CACHE.get(company_id)
    if hit is not None and time.monotonic() - hit[0] < _APPROVER_TTL_SECONDS:
        rows = hit[1]
    else:
        rows = _compute_approvers(db, company_id)
        _APPROVER_CACHE[company_id] = (time.monotonic(), rows)
    return [r for r in rows if r["user_id"] != exclude_user_id][:limit]


def _compute_approvers(db: Session, company_id: uuid.UUID, limit: int = 201) -> list[dict]:
    """Scans at most 2,000 users; returns up to `limit` approvers (one spare so
    an excluded caller never shortens the list below the requested limit)."""
    exclude_user_id = None
    users = db.scalars(select(models.User).where(
        models.User.company_id == company_id, models.User.status == "active",
        models.User.deleted_at.is_(None)).order_by(models.User.full_name, models.User.id).limit(2000)).all()
    out = []
    names = user_names(db, [u.id for u in users])
    for u in users:
        if u.id == exclude_user_id:
            continue
        if can_do(db, u, "approve"):
            out.append({"user_id": u.id, "name": names.get(u.id) or u.email, "email": u.email})
            if len(out) >= limit:
                break
    return out


# ── readiness ───────────────────────────────────────────────────────────────

def _emp_ref(e, reason: str, detail: str | None = None, **extra) -> dict:
    return {"id": e.id, "name": _name(e), "code": e.employee_code, "reason": reason, "detail": detail, **extra}


def _check(key, level, title, detail, employees=None, action=None, count=None) -> dict:
    employees = employees or []
    return {"key": key, "level": level, "title": title, "detail": detail,
            "count": len(employees) if count is None else count,
            "employees": employees[:MAX_LISTED], "employees_truncated": len(employees) > MAX_LISTED,
            "action": action}


def readiness(db: Session, company_id: uuid.UUID, year: int, month: int) -> dict:
    run = db.scalar(select(models.PayrollRun).where(
        models.PayrollRun.company_id == company_id, models.PayrollRun.period_year == year,
        models.PayrollRun.period_month == month))
    target = run or period_run(company_id, year, month)
    ctx = pp._Ctx(db, company_id, target, structure_only=True)
    label = period_label(year, month)

    unassigned, joins_after, left, new_joiners, exits, rate_paid, currency, no_bank, no_deductions, no_attendance = (
        [] for _ in range(10))
    salaried = 0
    future = pp.future_assignment_starts(db, target, [e.id for e in ctx.employees])
    for emp in ctx.employees:
        rate = pp.is_rate_paid(emp)
        start, end = pp._payable_window(ctx, emp)
        if rate and emp.contract_rate_currency and emp.contract_rate_currency.upper() != ctx.payroll_currency:
            currency.append(_emp_ref(emp, "currency_mismatch", pp.skip_reason(ctx, emp)["detail"]))
            continue
        if start > end:
            r = pp.skip_reason(ctx, emp, future.get(emp.id))
            (joins_after if r["reason"] == "joins_after_period" else left).append(
                _emp_ref(emp, r["reason"], r["detail"]))
            continue
        if rate:
            rate_paid.append(_emp_ref(emp, "rate_paid", f"Paid from the {emp.contract_rate_unit} rate card."))
        else:
            part = pp._structure_part(ctx, emp)
            if part is None:
                r = pp.skip_reason(ctx, emp, future.get(emp.id))
                unassigned.append(_emp_ref(emp, r["reason"], r["detail"]))
                continue
            salaried += 1
            if emp.id not in ctx.has_attendance:
                no_attendance.append(_emp_ref(emp, "no_attendance", "No attendance recorded this month."))
            asg = ctx.assignments.get(emp.id) or []
            struct_lines = ctx.lines.get(asg[-1].structure_id, []) if asg else []
            if (struct_lines and (ctx.flags['pf_enabled'] or ctx.flags['esi_enabled'])
                    and not any(_is_pf_esi_line(ln.component) for ln in struct_lines)):
                no_deductions.append(_emp_ref(
                    emp, "no_statutory_deduction",
                    "Salary structure has no PF or ESI line, so nothing is deducted for them."))
            if emp.date_of_joining and target.from_date < emp.date_of_joining <= target.to_date:
                new_joiners.append(_emp_ref(
                    emp, "new_joiner", f"Joined {_day(emp.date_of_joining)}; paid for {part['payable_days']:g} of "
                                       f"{part['working_days']:g} working days.",
                    paid_days=part["payable_days"], working_days=part["working_days"]))
        lwd = ctx.lwd.get(emp.id)
        if lwd is not None and target.from_date <= lwd <= target.to_date:
            exits.append(_emp_ref(emp, "exit", f"Last working day {_day(lwd)}; paid up to that day."))
        if not _bank_ok(emp):
            no_bank.append(_emp_ref(emp, "no_bank_account",
                                    "No bank account / IFSC on file -- the payslip is made but the salary is held."))

    checks = []
    if unassigned:
        # Interns, contractors and owners are often not on payroll, so this only
        # stops the run when there is nobody at all to pay. Otherwise the people
        # without a salary are listed here and left out, never silently.
        nobody_paid = salaried == 0 and not rate_paid
        checks.append(_check(
            "salary_assignment", "blocker" if nobody_paid else "warning",
            f"{len(unassigned)} employee{'s' if len(unassigned) != 1 else ''} without a salary",
            ("Nobody has a salary yet, so there is nothing to pay. Assign salaries first."
             if nobody_paid else
             "They will be left out of this payroll. Assign a salary if they should be paid."), unassigned,
            {"label": "Assign salaries", "route": "payroll/salary-setup/assign?filter=unassigned"}))
    else:
        checks.append(_check("salary_assignment", "ok", "Every employee has a salary",
                             f"{salaried} salaried" + (f" · {len(rate_paid)} paid from a rate card" if rate_paid else "")
                             + ".", count=salaried))

    prev = previous_run(db, company_id, year, month, states=None)
    if prev is None:
        checks.append(_check("previous_run", "ok", "No earlier payroll run", "This is the first payroll run.",
                             count=0))
    elif prev.status in RELEASED_STATES:
        who = user_names(db, [prev.locked_by]).get(prev.locked_by)
        checks.append(_check(
            "previous_run", "ok", f"{period_label(prev.period_year, prev.period_month)} payroll is "
                                  f"{'locked and paid' if prev.status == pp.RUN_PAID else 'locked'}",
            (f"Locked {_day(prev.locked_at.date())}" if prev.locked_at else "Locked")
            + (f" by {who}." if who else "."), count=0))
    else:
        state = {"draft": "not generated", "processed": "generated, not approved",
                 "approved": "approved, not locked"}.get(prev.status, prev.status)
        checks.append(_check(
            "previous_run", "blocker",
            f"{period_label(prev.period_year, prev.period_month)} payroll is not locked",
            f"It is {state}. Lock it first so its figures can't change after this month is paid.",
            count=1, action={"label": "Open that run", "route": f"payroll/runs/{prev.id}"}))

    missing, soft = _statutory_gaps(db, company_id, ctx)
    if missing:
        checks.append(_check("statutory_settings", "blocker", "Statutory settings are incomplete",
                             "Missing: " + ", ".join(missing) + ".", count=len(missing),
                             action={"label": "Open statutory settings", "route": "payroll/settings/statutory"}))
    else:
        checks.append(_check("statutory_settings", "ok", "Statutory settings are complete",
                             ("; ".join(soft) + "." if soft else "Nothing is missing."), count=0))
    # Only an inconsistency is worth a warning: some employees have PF / ESI
    # and these do not. When nobody has them (a company that is not registered
    # for PF / ESI) that is a normal setup, so it is only an info line.
    if no_deductions and len(no_deductions) < salaried:
        n = len(no_deductions)
        checks.append(_check(
            "no_statutory_deduction", "warning",
            f"{n} employee{'s' if n != 1 else ''} with no PF or ESI deduction",
            "Other employees have PF or ESI deducted, but these salary structures do not. "
            "Add the line if they are covered; ignore this if they are not.", no_deductions,
            {"label": "Open salary setup", "route": "payroll/salary-setup"}))
    elif no_deductions:
        checks.append(_check(
            "no_statutory_deduction", "info", "No PF or ESI deduction in this payroll",
            "No salary structure deducts PF or ESI. That is fine if your company is not registered for them; "
            "otherwise turn them on in the salary structures.", count=len(no_deductions)))
    if soft:
        checks.append(_check("statutory_details", "warning", "Some statutory details are missing",
                             "; ".join(soft) + ".", count=len(soft),
                             action={"label": "Open company profile", "route": "settings/company"}))

    if no_bank:
        checks.append(_check(
            "bank_accounts", "warning",
            f"{len(no_bank)} employee{'s have' if len(no_bank) != 1 else ' has'} no bank account",
            "Their payslips are made, but their salary is held until the account is added.", no_bank,
            {"label": "Add bank details", "route": "people/bank-details"}))
    today = crud.company_today(db, company_id)
    if target.to_date > today and salaried:
        left_days = (target.to_date - today).days
        checks.append(_check(
            "period_not_finished", "warning",
            f"{label} is not over yet ({left_days} day{'s' if left_days != 1 else ''} left)",
            "Attendance and leave are only known up to today. Days not recorded yet are paid as worked, and an "
            "absence marked after you lock this run does not change it. Run payroll after month-end, or after "
            "your attendance cut-off."))
    if not ctx.lop_enabled and salaried:
        # Approved unpaid leave is only deducted while the Loss of Pay deduction setting is on.
        from . import leave_policy
        ids = [e.id for e in ctx.employees]
        by_emp: dict = {}
        for req, lt in db.execute(select(models.LeaveRequest, models.LeaveType)
                                  .join(models.LeaveType, models.LeaveType.id == models.LeaveRequest.leave_type_id)
                                  .where(models.LeaveRequest.employee_id.in_(ids), models.LeaveRequest.status == "approved",
                                         models.LeaveRequest.from_date <= target.to_date,
                                         models.LeaveRequest.to_date >= target.from_date)).all():
            if leave_policy.is_lop_type(lt) or lt.is_paid is False:
                by_emp[req.employee_id] = by_emp.get(req.employee_id, 0.0) + float(req.days or 0)
        if by_emp:
            people = [_emp_ref(e, "lop_leave_not_deducted", f"{by_emp[e.id]:g} day(s) of approved unpaid leave.")
                      for e in ctx.employees if e.id in by_emp]
            checks.append(_check(
                "lop_leave_not_deducted", "warning",
                f"{len(people)} employee{'s have' if len(people) != 1 else ' has'} approved unpaid leave that will NOT be deducted",
                "The Loss of Pay deduction setting is off, so these days are paid in full. Turn it on in payroll "
                "settings (Deductions Configuration) before calculating if they should lose pay.",
                people, {"label": "Open Loss of Pay setting", "route": "payroll/statutory-settings"}))
    if no_attendance:
        checks.append(_check(
            "attendance_missing", "warning",
            f"No attendance recorded for {len(no_attendance)} employee{'s' if len(no_attendance) != 1 else ''}",
            "Pay is cut only for recorded absences, so they will be paid for every working day they were "
            "employed. If attendance should have been tracked for this month, record it before calculating.",
            no_attendance, {"label": "Open attendance", "route": "attendance"}))
    if joins_after:
        checks.append(_check("joins_after_period", "info",
                             f"{len(joins_after)} employee{'s join' if len(joins_after) != 1 else ' joins'} after "
                             f"{calendar.month_name[month]}", "They are not paid this month. No action needed.",
                             joins_after))
    if left:
        checks.append(_check("left_before_period", "info", f"{len(left)} not paid: left before this period",
                             "Their last working day was before the period started.", left))
    if new_joiners:
        checks.append(_check("new_joiners", "info",
                             f"{len(new_joiners)} new joiner{'s' if len(new_joiners) != 1 else ''} this month",
                             "Pay is prorated from the joining date.", new_joiners))
    if exits:
        checks.append(_check("exits", "info", f"{len(exits)} employee{'s' if len(exits) != 1 else ''} leaving",
                             "Pay is prorated up to the last working day.", exits))
    if rate_paid:
        checks.append(_check("freelancers", "info",
                             f"{len(rate_paid)} paid from a rate card",
                             "Freelancers and contract staff with an hourly / daily rate are paid for approved "
                             "time, not from a salary structure. Counted separately.", rate_paid))
    if currency:
        checks.append(_check("currency_mismatch", "info", f"{len(currency)} paid outside payroll",
                             f"Their rate is not in {ctx.payroll_currency}; amounts are never converted.", currency))

    wd = len(ctx.working_dates(None))
    blockers = sum(1 for c in checks if c["level"] == "blocker")
    return {
        "period": {"year": year, "month": month, "label": label, "from_date": target.from_date,
                   "to_date": target.to_date, "days_in_month": (target.to_date - target.from_date).days + 1,
                   "working_days": wd, "pay_day": target.to_date, "pay_day_source": "default_last_day",
                   "inputs_cutoff": None, "employees_in_scope": len(ctx.employees), "salaried": salaried,
                   "rate_paid": len(rate_paid)},
        "run": {"id": run.id, "status": run.status, "run_no": run.run_no} if run is not None else None,
        "checks": checks,
        "blockers": blockers,
        "warnings": sum(1 for c in checks if c["level"] == "warning"),
        "can_start": blockers == 0,
    }


def _statutory_gaps(db: Session, company_id: uuid.UUID, ctx) -> tuple[list, list]:
    comps = list(ctx.components.values())
    has_pt = any((c.code or "").upper() == "PT" or "professional tax" in (c.name or "").lower() for c in comps)
    # A company that is not registered for PF / ESI is a normal case: a missing
    # PF or ESI component is never a blocker. Only a PF line that cannot work
    # (no wage ceiling) is.
    pf_in_use = any(_is_pf_line(ln.component) for lines in ctx.lines.values() for ln in lines)
    missing = []
    if pf_in_use and (not ctx.pf_ceiling or ctx.pf_ceiling <= 0):
        missing.append("PF wage ceiling")
    soft = []
    if not (ctx.company and (ctx.company.pan or "").strip()):
        soft.append("company PAN is not set")
    if not has_pt:
        soft.append("no Professional Tax component")
    return missing, soft


def _is_pf_line(comp) -> bool:
    return comp is not None and (comp.calc_type == "stat_pf" or
                                 ((comp.code or "").upper() in ("PF", "EPF") and comp.component_type == "deduction"))


# ── one run's data: slips, lines, previous run, holds, reasons ──────────────

class RunData:
    """Loads one run (optionally limited to [employee_ids]) with a fixed
    number of queries, and explains each employee's pay."""

    def __init__(self, db: Session, run: models.PayrollRun, employee_ids=None, with_prev: bool = True):
        self.db, self.run = db, run
        self.company_id = run.company_id
        self.components = _components(db, run.company_id)
        self.slips = self._load_slips(run.id, employee_ids)
        self.lines = self._load_lines(run.id, employee_ids)
        self.prev_run = previous_run(db, run.company_id, run.period_year, run.period_month) if with_prev else None
        self.prev_slips, self.prev_lines = {}, {}
        if self.prev_run is not None:
            self.prev_slips = self._load_slips(self.prev_run.id, employee_ids)
            self.prev_lines = self._load_lines(self.prev_run.id, employee_ids)
        self.holds = _safe(db, lambda: {h.slip_id: h for h in db.scalars(select(models.PayrollSalaryHold).where(
            models.PayrollSalaryHold.payroll_run_id == run.id, models.PayrollSalaryHold.released_at.is_(None)))}, {})
        self.days_in_month = (run.to_date - run.from_date).days + 1
        self.lop_basis = statutory_rules.company_flags(db.get(models.CompanySettings, run.company_id))["lop_day_basis"]
        self._load_people(set(self.slips) | set(self.prev_slips))
        self._revised = None

    def _load_slips(self, run_id, employee_ids) -> dict:
        q = select(models.SalarySlip).where(models.SalarySlip.payroll_run_id == run_id)
        if employee_ids is not None:
            q = q.where(models.SalarySlip.employee_id.in_(list(employee_ids) or [uuid.uuid4()]))
        return {s.employee_id: s for s in self.db.scalars(q)}

    def _load_lines(self, run_id, employee_ids) -> dict:
        q = (select(models.SalarySlipLine.slip_id, models.SalarySlipLine.component_id, models.SalarySlipLine.amount)
             .join(models.SalarySlip, models.SalarySlip.id == models.SalarySlipLine.slip_id)
             .where(models.SalarySlip.payroll_run_id == run_id))
        if employee_ids is not None:
            q = q.where(models.SalarySlip.employee_id.in_(list(employee_ids) or [uuid.uuid4()]))
        out: dict = defaultdict(list)
        for slip_id, comp_id, amount in self.db.execute(q):
            comp = self.components.get(comp_id)
            if comp is not None:
                out[slip_id].append((comp, float(amount or 0)))
        return out

    def _load_people(self, ids):
        self.people = {}
        if not ids:
            self.lwd = {}
            return
        rows = self.db.execute(
            select(models.Employee, models.Department.name, models.Designation.name)
            .outerjoin(models.Department, models.Department.id == models.Employee.department_id)
            .outerjoin(models.Designation, models.Designation.id == models.Employee.designation_id)
            .where(models.Employee.id.in_(list(ids)))).all()
        for e, dept, desig in rows:
            self.people[e.id] = SimpleNamespace(emp=e, name=_name(e), code=e.employee_code, department=dept,
                                                designation=desig, doj=e.date_of_joining, bank_ok=_bank_ok(e))
        self.lwd = dict(self.db.execute(
            select(models.ExitRequestModel.employee_id, func.max(models.ExitRequestModel.last_working_day))
            .where(models.ExitRequestModel.employee_id.in_(list(ids)),
                   models.ExitRequestModel.status.in_(pp._EXIT_DONE_STATUSES),
                   models.ExitRequestModel.last_working_day.is_not(None))
            .group_by(models.ExitRequestModel.employee_id)).all())

    # -- line arithmetic ------------------------------------------------------
    @staticmethod
    def _by(lines, pred) -> float:
        return sum(a for c, a in lines if pred(c))

    def _parts(self, lines) -> dict:
        code = lambda c: (c.code or "").upper()  # noqa: E731
        return {
            "arrears": self._by(lines, lambda c: code(c) == pp.ARREARS_CODE)
            - self._by(lines, lambda c: code(c) == pp.ARREARS_RECOVERY_CODE),
            "one_time": self._by(lines, lambda c: c.component_type == "earning"
                                 and (c.calc_type == "var_annual" or code(c) in ONE_TIME_CODES)),
            "lop_ded": self._by(lines, lambda c: code(c) == "LOP-DED"),
            "regular": self._by(lines, lambda c: c.component_type == "earning" and c.calc_type != "var_annual"
                                and code(c) not in NON_REGULAR_CODES),
            "employer": self._by(lines, lambda c: c.component_type == "benefit"),
        }

    def _lop_proration(self, slip, regular: float, calendar_days: float | None = None) -> float:
        """Pay lost to attendance LOP, from the regular earnings actually paid (the month was cut by
        one 1/divisor per day, divisor per the company's Loss of Pay day basis)."""
        lop, payable = float(slip.lop_days or 0), float(slip.payable_days or 0)
        if lop <= 0 or payable <= 0:
            return 0.0
        div = statutory_rules.lop_divisor(self.lop_basis, float(slip.working_days or 0),
                                          calendar_days or self.days_in_month)
        kept = 1.0 - lop / div
        return regular * (lop / div) / kept if kept > 0.001 else 0.0

    @property
    def revised(self) -> dict:
        """{employee_id: from_date} of employees whose salary (structure or
        CTC) in force changed between the previous run and this one."""
        if self._revised is None:
            self._revised = {}
            prev_to = self.prev_run.to_date if self.prev_run is not None else None
            ids = [e for e in self.slips if e in self.prev_slips] if prev_to else []
            if ids:
                by_emp: dict = defaultdict(list)
                for a in self.db.scalars(select(models.SalaryStructureAssignment).where(
                        models.SalaryStructureAssignment.employee_id.in_(ids),
                        models.SalaryStructureAssignment.from_date <= self.run.to_date)):
                    by_emp[a.employee_id].append(a)

                def in_force(lst, d):
                    cands = [a for a in lst if a.from_date <= d]
                    return max(cands, key=lambda a: (a.from_date, a.created_at), default=None)

                for emp_id, lst in by_emp.items():
                    now, before = in_force(lst, self.run.to_date), in_force(lst, prev_to)
                    if now is not None and (before is None or (now.structure_id, _money(now.annual_ctc))
                                            != (before.structure_id, _money(before.annual_ctc))):
                        self._revised[emp_id] = now.from_date
        return self._revised

    # -- reasons --------------------------------------------------------------
    def change(self, emp_id):
        slip, prev = self.slips.get(emp_id), self.prev_slips.get(emp_id)
        if slip is None or prev is None:
            return None, None
        delta = _money(float(slip.net_pay) - float(prev.net_pay))
        return delta, _pct(float(slip.net_pay), float(prev.net_pay))

    def reasons(self, emp_id) -> list[dict]:
        slip = self.slips[emp_id]
        lines = self.lines.get(slip.id, [])
        p = self.people.get(emp_id)
        run = self.run
        out = []

        def add(code, label, severity):
            out.append({"code": code, "label": label, "severity": severity})

        code = lambda c: (c.code or "").upper()  # noqa: E731
        if p is not None and p.doj and run.from_date <= p.doj <= run.to_date and (
                p.doj > run.from_date or emp_id not in self.prev_slips):
            add("new_joiner", f"Joined {_day(p.doj)} · {float(slip.payable_days or 0):g} of "
                              f"{float(slip.working_days or 0):g} days paid", "info")
        lwd = self.lwd.get(emp_id)
        if lwd is not None and run.from_date <= lwd <= run.to_date:
            add("exit", f"Last working day {_day(lwd)}", "info")
        if emp_id in self.revised:
            add("revision", f"Salary revised from {_day(self.revised[emp_id])}", "info")
        arrears = self._by(lines, lambda c: code(c) == pp.ARREARS_CODE)
        if arrears > 0:
            add("arrears", f"Arrears {inr(arrears)}", "info")
        recovery = self._by(lines, lambda c: code(c) == pp.ARREARS_RECOVERY_CODE)
        if recovery > 0:
            add("arrears_recovery", f"Arrears recovered {inr(recovery)}", "warning")
        for c, a in lines:
            if c.component_type == "earning" and a > 0 and (c.calc_type == "var_annual" or code(c) in ONE_TIME_CODES):
                add("one_time_pay", f"{c.name} {inr(a)}", "info")
        lop_days = float(slip.lop_days or 0)
        lop_amount = self._by(lines, lambda c: code(c) == "LOP-DED")
        if lop_days > 0 or lop_amount > 0:
            label = f"{lop_days:g} LOP day{'s' if lop_days != 1 else ''}" if lop_days > 0 else "Loss of pay"
            add("lop", label + (f" ({inr(lop_amount)})" if lop_amount > 0 else ""), "warning")
        flags = [f for f in (slip.flags or "").split(",") if f]
        if pp.FLAG_CAPPED in flags:
            add("deductions_capped", "Deductions capped at gross pay", "critical")
        short = next((f for f in flags if f.startswith(pp.FLAG_STATUTORY_SHORT)), None)
        if short:
            amount = float(short.split(":", 1)[1]) if ":" in short else 0
            add("statutory_shortfall", f"Statutory deductions short by {inr(amount)}", "critical")
        carry = self._by(lines, lambda c: code(c) == pp.CARRY_FORWARD_CODE)
        if carry > 0:
            add("carry_forward", f"Deductions carried in {inr(carry)}", "warning")
        hold = self.holds.get(slip.id)
        if hold is not None:
            add("held", f"Held · {hold.reason}", "warning")
        elif p is not None and not p.bank_ok and float(slip.net_pay or 0) > 0:
            add("no_bank_account", "No bank account", "warning")
        if float(slip.net_pay or 0) <= 0 and float(slip.gross_pay or 0) > 0:
            add("zero_net", "Net pay is zero", "critical")
        loan = self._by(lines, lambda c: code(c) == pp.LOAN_EMI_CODE)
        if loan > 0:
            add("loan_emi", f"Loan EMI {inr(loan)}", "info")
        _delta, pct = self.change(emp_id)
        if pct is not None and abs(pct) > CHANGE_THRESHOLD_PCT \
                and not any(r["code"] not in TRIVIAL_REASONS for r in out):
            add("net_change", f"Net pay {'up' if pct > 0 else 'down'} {abs(pct):g}%", "warning")
        return out

    def status(self, emp_id) -> str:
        slip = self.slips[emp_id]
        if slip.id in self.holds:
            return "held"
        return "paid" if slip.status == "paid" else "ready"

    def row(self, emp_id) -> dict:
        slip = self.slips[emp_id]
        p = self.people.get(emp_id)
        prev = self.prev_slips.get(emp_id)
        delta, pct = self.change(emp_id)
        hold = self.holds.get(slip.id)
        return {
            "employee": {"id": emp_id, "name": p.name if p else "—", "code": p.code if p else None},
            "department": p.department if p else None, "designation": p.designation if p else None,
            "slip_id": slip.id, "gross": _money(slip.gross_pay), "deductions": _money(slip.total_deductions),
            "prev_net": _money(prev.net_pay) if prev is not None else None, "net": _money(slip.net_pay),
            "change_amount": delta, "change_pct": pct, "reasons": self.reasons(emp_id),
            "status": self.status(emp_id),
            "paid_days": (float(slip.payable_days) - pp.slip_lop_leave_days(slip)) if slip.payable_days is not None else None,
            "working_days": float(slip.working_days) if slip.working_days is not None else None,
            "lop_days": float(slip.lop_days or 0) + pp.slip_lop_leave_days(slip), "days_in_month": self.days_in_month,
            "hold_reason": hold.reason if hold is not None else None,
        }

    # -- totals / bridge ------------------------------------------------------
    def totals(self, slips: dict, lines: dict) -> dict:
        gross = sum(float(s.gross_pay or 0) for s in slips.values())
        ded = sum(float(s.total_deductions or 0) for s in slips.values())
        net = sum(float(s.net_pay or 0) for s in slips.values())
        employer = sum(self._by(lines.get(s.id, []), lambda c: c.component_type == "benefit") for s in slips.values())
        reimb = sum(float(s.reimbursements_total or 0) for s in slips.values())
        return {"payslips": len(slips), "gross": _money(gross), "deductions": _money(ded), "net": _money(net),
                "employer_contributions": _money(employer), "employer_cost": _money(gross + employer),
                "reimbursements": _money(reimb)}

    def bridge(self) -> list[dict]:
        """Previous run's net -> this run's net, split into new joiners,
        exits, revisions & arrears, one-time pay, loss of pay and other
        (the remainder, so the steps always add up exactly)."""
        cur_net = sum(float(s.net_pay or 0) for s in self.slips.values())
        prev_net = sum(float(s.net_pay or 0) for s in self.prev_slips.values())
        names = lambda ids: [self.people[i].name for i in ids if i in self.people][:5]  # noqa: E731
        joiners = [e for e in self.slips if e not in self.prev_slips]
        leavers = [e for e in self.prev_slips if e not in self.slips]
        buckets = {"revisions_arrears": [0.0, []], "one_time_pay": [0.0, []], "lop": [0.0, []], "other": [0.0, []]}
        for e, slip in self.slips.items():
            prev = self.prev_slips.get(e)
            if prev is None:
                continue
            cp, pp_ = self._parts(self.lines.get(slip.id, [])), self._parts(self.prev_lines.get(prev.id, []))
            delta = float(slip.net_pay or 0) - float(prev.net_pay or 0)
            lop_now = cp["lop_ded"] + self._lop_proration(slip, cp["regular"])
            prev_days = (self.prev_run.to_date - self.prev_run.from_date).days + 1 if self.prev_run is not None else None
            lop_before = pp_["lop_ded"] + self._lop_proration(prev, pp_["regular"], prev_days)
            lop = -(lop_now - lop_before)
            one_time = cp["one_time"] - pp_["one_time"]
            arrears = cp["arrears"] - pp_["arrears"]
            regular = (cp["regular"] + self._lop_proration(slip, cp["regular"])) \
                - (pp_["regular"] + self._lop_proration(prev, pp_["regular"], prev_days))
            revision = arrears + (regular if e in self.revised else 0.0)
            other = delta - revision - one_time - lop
            for key, amount in (("revisions_arrears", revision), ("one_time_pay", one_time), ("lop", lop),
                                ("other", other)):
                if abs(amount) >= 0.5:
                    buckets[key][0] += amount
                    buckets[key][1].append(e)
        labels = {"revisions_arrears": "Salary revisions and arrears", "one_time_pay": "One-time pay",
                  "lop": "Loss of pay", "other": "Other changes (tax, deductions, days worked)"}
        prev_label = period_label(self.prev_run.period_year, self.prev_run.period_month) if self.prev_run else None
        out = [{"key": "previous_net", "label": f"{prev_label} net pay" if prev_label else "No previous run",
                "amount": _money(prev_net), "count": len(self.prev_slips), "employees": []},
               {"key": "new_joiners",
                # In the very first run everyone is "new" to payroll; say that, not "new joiners".
                "label": (f"{len(joiners)} {'person' if len(joiners) == 1 else 'people'} paid for the first time"
                          if self.prev_run is None else
                          f"{len(joiners)} new joiner{'s' if len(joiners) != 1 else ''}"),
                "amount": _money(sum(float(self.slips[e].net_pay or 0) for e in joiners)),
                "count": len(joiners), "employees": names(joiners)},
               {"key": "exits", "label": f"{len(leavers)} left", "count": len(leavers), "employees": names(leavers),
                "amount": -_money(sum(float(self.prev_slips[e].net_pay or 0) for e in leavers))}]
        for key in ("revisions_arrears", "one_time_pay", "lop"):
            amount, ids = buckets[key]
            out.append({"key": key, "label": labels[key], "amount": _money(amount), "count": len(ids),
                        "employees": names(ids)})
        known = sum(i["amount"] for i in out)
        other_amount = _money(cur_net - known)
        out.append({"key": "other", "label": labels["other"], "amount": other_amount,
                    "count": len(buckets["other"][1]), "employees": names(buckets["other"][1])})
        out.append({"key": "current_net", "label": f"{period_label(self.run.period_year, self.run.period_month)} "
                                                   "net pay", "amount": _money(cur_net), "count": len(self.slips),
                    "employees": []})
        return out


def exclusions(db: Session, run: models.PayrollRun, slip_employee_ids) -> list[dict]:
    """Employees in the run's scope with no slip, each with a reason. An
    employee who is payable NOW but has no slip (data changed after the run
    was generated) gets 'not_in_run'."""
    if run.status not in pp.GENERATED_STATES:
        return []
    ctx = pp._Ctx(db, run.company_id, run, structure_only=True)
    missing = [e for e in ctx.employees if e.id not in slip_employee_ids]
    if not missing:
        return []
    future = pp.future_assignment_starts(db, run, [e.id for e in missing])
    depts = dict(db.execute(select(models.Department.id, models.Department.name).where(
        models.Department.id.in_([e.department_id for e in missing if e.department_id] or [uuid.uuid4()]))).all())
    out = []
    for emp in missing:
        start, end = pp._payable_window(ctx, emp)
        payable = start <= end and (
            (pp.is_rate_paid(emp) and not (emp.contract_rate_currency
                                           and emp.contract_rate_currency.upper() != ctx.payroll_currency))
            or (not pp.is_rate_paid(emp) and pp._structure_part(ctx, emp) is not None))
        if payable:
            r = {"reason": "not_in_run", "label": "Not in this run yet",
                 "detail": "Payable now -- regenerate the run to include."}
        else:
            r = pp.skip_reason(ctx, emp, future.get(emp.id))
        out.append({"employee": {"id": emp.id, "name": _name(emp), "code": emp.employee_code},
                    "department": depts.get(emp.department_id), "designation": None, "slip_id": None,
                    "gross": None, "deductions": None, "prev_net": None, "net": None, "change_amount": None,
                    "change_pct": None, "status": "excluded",
                    "reasons": [{"code": r["reason"], "label": r["detail"] or r["label"],
                                 "severity": "warning" if r["reason"] == "not_in_run" else "info"}],
                    "paid_days": None, "working_days": None, "lop_days": None,
                    "days_in_month": (run.to_date - run.from_date).days + 1, "hold_reason": None})
    return out


def run_summary(db: Session, run: models.PayrollRun, user: models.User) -> dict:
    data = RunData(db, run)
    cur = data.totals(data.slips, data.lines)
    excluded = exclusions(db, run, set(data.slips))
    prev = None
    change_pct = {k: None for k in ("gross", "deductions", "net", "employer_cost")}
    change_amount = dict(change_pct)
    if data.prev_run is not None:
        pt = data.totals(data.prev_slips, data.prev_lines)
        prev = {"run_id": data.prev_run.id, "status": data.prev_run.status,
                "period_label": period_label(data.prev_run.period_year, data.prev_run.period_month), "totals": pt}
        for k in change_pct:
            change_pct[k] = _pct(cur[k], pt[k])
            change_amount[k] = _money(cur[k] - pt[k])
    rows = [data.row(e) for e in data.slips]
    held_net = sum(r["net"] or 0 for r in rows if r["status"] == "held")
    return {
        "run": enrich_run(db, run, user),
        "period_label": period_label(run.period_year, run.period_month),
        "counts": {
            "payslips": len(data.slips), "held": sum(1 for r in rows if r["status"] == "held"),
            "not_paid": len(excluded), "flagged": sum(1 for s in data.slips.values() if s.flags),
            "new_joiners": sum(1 for r in rows if any(x["code"] == "new_joiner" for x in r["reasons"])),
            "exits": sum(1 for r in rows if any(x["code"] == "exit" for x in r["reasons"])),
            "changed": sum(1 for r in rows if r["change_pct"] is not None
                           and abs(r["change_pct"]) > CHANGE_THRESHOLD_PCT),
        },
        "totals": cur, "previous": prev, "change_pct": change_pct, "change_amount": change_amount,
        "bridge": data.bridge(), "held_net": _money(held_net),
    }


REGISTER_FILTERS = ("all", "attention", "changed", "new", "held", "excluded")


def _matches(row: dict, flt: str) -> bool:
    codes = {r["code"] for r in row["reasons"]}
    if flt == "all":
        return True
    if flt == "excluded":
        return row["status"] == "excluded"
    if row["status"] == "excluded":
        return flt == "attention"
    if flt == "attention":
        return bool(codes - TRIVIAL_REASONS)
    if flt == "changed":
        return row["change_pct"] is not None and abs(row["change_pct"]) > CHANGE_THRESHOLD_PCT
    if flt == "new":
        return "new_joiner" in codes
    if flt == "held":
        return row["status"] == "held"
    return False


def run_register(db: Session, run: models.PayrollRun, flt: str = "all", q: str | None = None,
                 cursor: str | None = None, limit: int = 100) -> dict:
    data = RunData(db, run)
    rows = [data.row(e) for e in data.slips] + exclusions(db, run, set(data.slips))
    if q and q.strip():
        needle = q.strip().lower()
        rows = [r for r in rows if needle in (r["employee"]["name"] or "").lower()
                or needle in (r["employee"]["code"] or "").lower()]
    counts = {f: sum(1 for r in rows if _matches(r, f)) for f in REGISTER_FILTERS}
    rows = [r for r in rows if _matches(r, flt)]
    rows.sort(key=lambda r: ((r["employee"]["name"] or "").lower(), str(r["employee"]["id"])))
    if cursor:
        key, last_id = crud.decode_cursor(cursor)
        rows = [r for r in rows if ((r["employee"]["name"] or "").lower(), str(r["employee"]["id"]))
                > (key, str(last_id))]
    page = rows[:limit]
    next_cursor = None
    if len(rows) > limit and page:
        last = page[-1]
        next_cursor = crud.encode_cursor((last["employee"]["name"] or "").lower(), last["employee"]["id"])
    prev = None
    if data.prev_run is not None:
        prev = {"id": data.prev_run.id, "period_label": period_label(data.prev_run.period_year,
                                                                     data.prev_run.period_month)}
    return {"items": page, "next_cursor": next_cursor, "counts": counts,
            "threshold_pct": CHANGE_THRESHOLD_PCT, "previous_run": prev}


def register_export_rows(db: Session, run: models.PayrollRun) -> tuple[list[str], list[list]]:
    """Payroll register: one row per payslip, one column per component."""
    data = RunData(db, run, with_prev=False)
    used: dict = {}
    for lines in data.lines.values():
        for c, _a in lines:
            used[c.id] = c
    order = {"earning": 0, "deduction": 1, "tax": 2, "benefit": 3}
    comps = sorted(used.values(), key=lambda c: (order.get(c.component_type, 9), c.name.lower()))
    columns = ["Employee Code", "Employee Name", "Department", "Designation", "Working Days", "Paid Days",
               "LOP Days"] + [f"{c.name} ({c.component_type})" for c in comps] + [
        "Gross Pay", "Total Deductions", "Net Pay", "Reimbursements", "Total Payable", "Status", "Held Reason",
        "Bank Account", "IFSC", "Flags"]
    out = []
    for emp_id, slip in sorted(data.slips.items(), key=lambda kv: (data.people[kv[0]].name.lower()
                                                                     if kv[0] in data.people else "")):
        p = data.people.get(emp_id)
        amounts = defaultdict(float)
        for c, a in data.lines.get(slip.id, []):
            amounts[c.id] += a
        hold = data.holds.get(slip.id)
        out.append([
            p.code if p else "", p.name if p else "", (p.department if p else "") or "",
            (p.designation if p else "") or "", f"{float(slip.working_days or 0):g}",
            f"{float(slip.payable_days or 0):g}", f"{float(slip.lop_days or 0):g}",
            *[f"{amounts.get(c.id, 0):.2f}" for c in comps],
            f"{float(slip.gross_pay):.2f}", f"{float(slip.total_deductions):.2f}", f"{float(slip.net_pay):.2f}",
            f"{float(slip.reimbursements_total or 0):.2f}",
            f"{float(slip.net_pay) + float(slip.reimbursements_total or 0):.2f}",
            "Held" if hold else ("Paid" if slip.status == "paid" else "Ready"), hold.reason if hold else "",
            (p.emp.bank_account_no if p else "") or "", (p.emp.bank_ifsc if p else "") or "", slip.flags or "",
        ])
    return columns, out


# ── payslip compare ─────────────────────────────────────────────────────────

def compare_slip(db: Session, slip: models.SalarySlip, run: models.PayrollRun, released_only: bool) -> dict:
    prev_q = (select(models.SalarySlip, models.PayrollRun)
              .join(models.PayrollRun, models.PayrollRun.id == models.SalarySlip.payroll_run_id)
              .where(models.SalarySlip.employee_id == slip.employee_id,
                     models.PayrollRun.company_id == run.company_id,
                     models.PayrollRun.period_year * 100 + models.PayrollRun.period_month
                     < run.period_year * 100 + run.period_month))
    if released_only:
        prev_q = prev_q.where(models.PayrollRun.status.in_(tuple(RELEASED_STATES)))
    found = db.execute(prev_q.order_by(models.PayrollRun.period_year.desc(),
                                       models.PayrollRun.period_month.desc()).limit(1)).first()
    prev_slip, prev_run = (found[0], found[1]) if found else (None, None)

    data = RunData(db, run, employee_ids={slip.employee_id}, with_prev=False)
    if prev_slip is not None:
        data.prev_run = prev_run
        data.prev_slips = {slip.employee_id: prev_slip}
        prev_lines = data._load_lines(prev_run.id, {slip.employee_id})
        data.prev_lines = prev_lines
        data._load_people({slip.employee_id})
    cur_lines = data.lines.get(slip.id, [])
    old_lines = data.prev_lines.get(prev_slip.id, []) if prev_slip is not None else []
    merged: dict = {}
    for which, lines in (("current", cur_lines), ("previous", old_lines)):
        for c, a in lines:
            row = merged.setdefault(c.id, {"component_id": c.id, "name": c.name, "code": c.code,
                                           "component_type": c.component_type, "previous": None, "current": None})
            row[which] = _money((row[which] or 0) + a)
    order = {"earning": 0, "deduction": 1, "tax": 2, "benefit": 3}
    lines = sorted(merged.values(), key=lambda r: (order.get(r["component_type"], 9), r["name"].lower()))
    for r in lines:
        r["change"] = _money((r["current"] or 0) - (r["previous"] or 0))

    def tot(field):
        cur = _money(getattr(slip, field))
        prev = _money(getattr(prev_slip, field)) if prev_slip is not None else None
        return {"current": cur, "previous": prev, "change": _money(cur - prev) if prev is not None else None}

    totals = {"gross": tot("gross_pay"), "deductions": tot("total_deductions"), "net": tot("net_pay")}
    reasons = data.reasons(slip.employee_id)
    pct = _pct(float(slip.net_pay), float(prev_slip.net_pay)) if prev_slip is not None else None
    prev_label = period_label(prev_run.period_year, prev_run.period_month) if prev_run is not None else None
    p = data.people.get(slip.employee_id)
    return {
        "slip_id": slip.id,
        "employee": {"id": slip.employee_id, "name": p.name if p else "—", "code": p.code if p else None},
        "period_label": period_label(run.period_year, run.period_month),
        "previous_slip_id": prev_slip.id if prev_slip is not None else None,
        "previous_period_label": prev_label,
        "lines": lines, "totals": totals, "change_pct": pct, "reasons": reasons,
        "why": why_sentence(totals["net"], pct, prev_label, reasons, lines),
    }


def why_sentence(net: dict, pct, prev_label, reasons, lines) -> str:
    if net["previous"] is None:
        first = "This is the first payslip."
        extra = [r["label"] for r in reasons if r["code"] in ("new_joiner", "lop", "arrears", "one_time_pay")]
        return " ".join([first] + [f"{x}." for x in extra])
    delta = net["change"] or 0
    if abs(delta) < 1:
        head = f"Net pay is the same as {prev_label}."
    else:
        head = (f"Net pay is {'up' if delta > 0 else 'down'} {inr(abs(delta))}"
                + (f" ({abs(pct):g}%)" if pct is not None else "") + f" from {prev_label}.")
    parts = [r["label"] for r in reasons if r["code"] not in TRIVIAL_REASONS and r["code"] != "net_change"]
    if not parts and abs(delta) >= 1:
        movers = sorted((r for r in lines if abs(r["change"]) >= 1), key=lambda r: -abs(r["change"]))[:3]
        if movers:
            parts.append("Biggest changes: " + ", ".join(
                f"{r['name']} {'+' if r['change'] > 0 else '-'}{inr(abs(r['change']))}" for r in movers))
    return " ".join([head] + [p if p.endswith(".") else p + "." for p in parts])


# ── activity ────────────────────────────────────────────────────────────────

def run_activity(db: Session, run: models.PayrollRun, limit: int = 500) -> list[dict]:
    logs = _run_logs(db, [run.id], RUN_EVENT_ACTIONS).get(run.id, [])[-limit:]
    names = user_names(db, {log.user_id for log in logs}
                       | {_uuid((log.changes or {}).get("approver_user_id")) for log in logs})
    out = []
    for log in logs:
        ch = dict(log.changes or {})
        who = names.get(log.user_id) or "Someone"
        note = None
        a = log.action
        if a == "create":
            typ, label = "created", f"{who} created the run"
        elif a == "generate":
            n = ch.get("slips_generated")
            typ, label = "generated", f"{who} generated the run" + (f" · {n} payslips" if n else "")
            skipped = ch.get("skipped")
            if skipped not in (None, "0", 0):
                label += f" · {skipped} not paid"
        elif a == "approval_reset":
            typ, label = "approval_reset", "Approval was voided" + (f" ({ch.get('reason')})" if ch.get("reason") else "")
        elif a == "submit":
            approver = names.get(_uuid(ch.get("approver_user_id")))
            typ, label = "submitted", f"{who} sent the run for approval" + (f" to {approver}" if approver else "")
            note = ch.get("note") or None
        elif a == "send_back":
            typ, label = "sent_back", f"{who} sent the run back"
            note = ch.get("comment") or None
        elif a == "approve":
            typ, label = "approved", f"{who} approved the run"
        elif a == "lock":
            typ, label = "locked", f"{who} locked the run and published payslips"
        elif a == "mark_paid":
            typ, label = "paid", f"{who} marked the run paid"
        elif a == "salary_hold":
            typ = "held"
            whose = f"{ch['employee_name']}'s" if ch.get("employee_name") else "an employee's"
            label = (f"{who} held {whose} salary" if ch.get("source") != "auto_bank"
                     else f"{whose[0].upper() + whose[1:]} salary was held automatically")
            note = ch.get("reason") or None
        elif a == "salary_release":
            typ, label = "released", f"{who} released {ch.get('employee_name') or 'a'}'s salary"
            note = ch.get("note") or None
        elif a == "statutory_filed":
            typ = "filed"
            label = f"{who} marked {ch.get('label') or ch.get('kind', '').upper()} " \
                    f"{'filed' if ch.get('filed', 'True') != 'False' else 'not filed'}"
            note = ch.get("reference") or None
        elif a == "bank_file":
            typ, label = "bank_file", f"{who} downloaded the bank file" + (
                f" · {ch.get('rows')} payments" if ch.get("rows") else "")
        else:
            typ, label = a, a
        out.append({"id": log.id, "type": typ, "label": label, "at": log.created_at, "actor_id": log.user_id,
                    "actor_name": names.get(log.user_id), "note": note,
                    "details": {k: v for k, v in ch.items() if k not in ("note", "comment")}})
    return out


def audit_run(db: Session, run: models.PayrollRun, user_id, action: str, changes: dict) -> None:
    crud.create_audit_log(db, run.company_id, user_id, action, "payroll_run", run.id,
                          changes={k: (str(v) if v is not None and not isinstance(v, (str, int, float, bool))
                                       else v) for k, v in changes.items()})


# ── submit / send back ──────────────────────────────────────────────────────

def submit_run(db: Session, run: models.PayrollRun, user: models.User, note: str | None,
               approver_user_id: uuid.UUID | None) -> None:
    if run.status != pp.RUN_GENERATED:
        raise WorkspaceError("Only a generated run that is not yet approved can be sent for approval."
                             if run.status != pp.RUN_DRAFT else "Generate the run before sending it for approval.")
    count = db.scalar(select(func.count(models.SalarySlip.id)).where(models.SalarySlip.payroll_run_id == run.id))
    if not count:
        raise WorkspaceError("This run has no payslips to approve.")
    approver = None
    if approver_user_id is not None:
        approver = db.get(models.User, approver_user_id)
        if approver is None or approver.company_id != run.company_id or approver.status != "active":
            raise WorkspaceError("Choose an active user of this company as the approver.", 422)
        if approver.id == (run.generated_by or user.id):
            raise WorkspaceError("The user who generated the run can't approve it -- choose someone else.", 422)
        if not can_do(db, approver, "approve"):
            raise WorkspaceError("That user doesn't have permission to approve payroll.", 422)
    audit_run(db, run, user.id, "submit", {"note": (note or "").strip() or None,
                                           "approver_user_id": approver.id if approver else None})
    label = period_label(run.period_year, run.period_month)
    if approver is not None:
        sender = user_names(db, [user.id]).get(user.id) or "A payroll user"
        crud.create_notification(
            db, run.company_id, approver.id, f"{label} payroll needs your approval",
            f"{sender} sent {label} payroll for your approval." + (f' Note: "{note.strip()}"' if note and note.strip()
                                                                   else ""),
            entity_type="payroll_run", entity_id=run.id)


def send_back_run(db: Session, run: models.PayrollRun, user: models.User, comment: str) -> None:
    if run.status not in (pp.RUN_GENERATED, pp.RUN_APPROVED):
        raise WorkspaceError("Only a generated or approved (not locked) run can be sent back.")
    if run.status == pp.RUN_APPROVED:
        pp.reset_approval(db, run, user.id, "sent back")
    audit_run(db, run, user.id, "send_back", {"comment": comment.strip()})
    label = period_label(run.period_year, run.period_month)
    who = user_names(db, [user.id]).get(user.id) or "The approver"
    notify = {run.generated_by} | {review_state(run, _run_logs(db, [run.id], _STATE_ACTIONS).get(run.id, []))
                                   .get("submitted_by")}
    for uid in notify - {None, user.id}:
        crud.create_notification(db, run.company_id, uid, f"{label} payroll was sent back",
                                 f'{who} sent {label} payroll back: "{comment.strip()}"',
                                 entity_type="payroll_run", entity_id=run.id)


# ── holds ───────────────────────────────────────────────────────────────────

def hold_out(db: Session, hold: models.PayrollSalaryHold) -> dict:
    e = db.get(models.Employee, hold.employee_id)
    names = user_names(db, [hold.held_by, hold.released_by])
    return {"id": hold.id, "slip_id": hold.slip_id, "payroll_run_id": hold.payroll_run_id,
            "employee": {"id": e.id, "name": _name(e), "code": e.employee_code},
            "reason": hold.reason, "source": hold.source, "held_at": hold.held_at,
            "held_by_name": names.get(hold.held_by), "released_at": hold.released_at,
            "released_by_name": names.get(hold.released_by), "active": hold.released_at is None}


def active_hold(db: Session, slip_id: uuid.UUID) -> models.PayrollSalaryHold | None:
    return db.scalar(select(models.PayrollSalaryHold).where(
        models.PayrollSalaryHold.slip_id == slip_id, models.PayrollSalaryHold.released_at.is_(None)))


def hold_salary(db: Session, user_id, slip: models.SalarySlip, run: models.PayrollRun, reason: str,
                source: str = "manual") -> models.PayrollSalaryHold:
    if slip.status == "paid":
        raise WorkspaceError("This salary is already marked paid and can't be held.")
    if active_hold(db, slip.id) is not None:
        raise WorkspaceError("This salary is already on hold.")
    hold = models.PayrollSalaryHold(
        id=uuid.uuid4(), company_id=run.company_id, payroll_run_id=run.id, slip_id=slip.id,
        employee_id=slip.employee_id, reason=reason.strip()[:300], source=source, held_by=user_id,
        held_at=datetime.datetime.now(datetime.timezone.utc))
    db.add(hold)
    db.flush()
    emp = db.get(models.Employee, slip.employee_id)
    audit_run(db, run, user_id, "salary_hold", {"slip_id": slip.id, "employee_id": slip.employee_id,
                                                "employee_name": _name(emp), "reason": hold.reason,
                                                "source": source})
    return hold


def release_salary(db: Session, user_id, hold: models.PayrollSalaryHold, run: models.PayrollRun,
                   note: str | None) -> models.PayrollSalaryHold:
    slip = db.get(models.SalarySlip, hold.slip_id)
    if slip is not None and slip.status == "paid":
        raise WorkspaceError("This salary is already marked paid.")
    hold.released_at = datetime.datetime.now(datetime.timezone.utc)
    hold.released_by = user_id
    hold.release_note = (note or "").strip()[:300] or None
    db.flush()
    emp = db.get(models.Employee, hold.employee_id)
    audit_run(db, run, user_id, "salary_release", {"slip_id": hold.slip_id, "employee_id": hold.employee_id,
                                                   "employee_name": _name(emp), "note": hold.release_note})
    return hold


def auto_hold_missing_bank(db: Session, run: models.PayrollRun, user_id) -> list:
    """At lock: every payable slip whose employee has no bank account / IFSC
    is held (source 'auto_bank') so the bank file never carries it."""
    held = {h.slip_id for h in db.scalars(select(models.PayrollSalaryHold).where(
        models.PayrollSalaryHold.payroll_run_id == run.id, models.PayrollSalaryHold.released_at.is_(None)))}
    out = []
    for slip, emp in db.execute(select(models.SalarySlip, models.Employee)
                                .join(models.Employee, models.Employee.id == models.SalarySlip.employee_id)
                                .where(models.SalarySlip.payroll_run_id == run.id)).all():
        payable = float(slip.net_pay or 0) + float(slip.reimbursements_total or 0)
        if slip.id in held or payable <= 0 or _bank_ok(emp):
            continue
        out.append(hold_salary(db, user_id, slip, run, "No bank account on file", source="auto_bank"))
    return out


def _late_payable_slips(db: Session, run: models.PayrollRun) -> list:
    """Salaries of a PAID run that are released (no active hold) but not paid yet."""
    held = select(models.PayrollSalaryHold.slip_id).where(
        models.PayrollSalaryHold.payroll_run_id == run.id, models.PayrollSalaryHold.released_at.is_(None))
    out = []
    for slip, emp in db.execute(select(models.SalarySlip, models.Employee)
                                .join(models.Employee, models.Employee.id == models.SalarySlip.employee_id)
                                .where(models.SalarySlip.payroll_run_id == run.id,
                                       models.SalarySlip.status != "paid", models.SalarySlip.id.not_in(held))).all():
        if round(float(slip.net_pay or 0) + float(slip.reimbursements_total or 0), 2) > 0 and _bank_ok(emp):
            out.append(slip)
    return out


def pay_released_salaries(db: Session, run: models.PayrollRun, user_id) -> int:
    """After the run is paid: mark the released-but-unpaid salaries paid (the
    late bank file has been paid out)."""
    if run.status != pp.RUN_PAID:
        raise WorkspaceError("Mark the whole run as paid first.")
    slips = _late_payable_slips(db, run)
    for slip in slips:
        slip.status = "paid"
    db.flush()
    if slips:
        audit_run(db, run, user_id, "mark_released_paid", {"count": len(slips)})
    return len(slips)


def release_resolved_bank_holds(db: Session, employee: models.Employee, user_id=None) -> int:
    """Once an employee's bank account and IFSC are on file, release the
    automatic "no bank account" holds on their unpaid payslips, so the next
    bank file carries them. Manual holds are never touched."""
    if not _bank_ok(employee):
        return 0
    n = 0
    for hold in db.scalars(select(models.PayrollSalaryHold).where(
            models.PayrollSalaryHold.employee_id == employee.id,
            models.PayrollSalaryHold.source == "auto_bank",
            models.PayrollSalaryHold.released_at.is_(None))):
        run = db.get(models.PayrollRun, hold.payroll_run_id)
        slip = db.get(models.SalarySlip, hold.slip_id)
        if run is None or slip is None or slip.status == "paid":
            continue
        release_salary(db, user_id, hold, run, "Bank details added")
        n += 1
    return n


# ── bank file / statutory ───────────────────────────────────────────────────

_CSV_FORMULA = ("=", "+", "-", "@", "\t", "\r")


def _csv_cell(v) -> str:
    s = "" if v is None else str(v)
    return "'" + s if s.startswith(_CSV_FORMULA) else s


def bank_file(db: Session, run: models.PayrollRun) -> tuple[str, dict]:
    """Bank advice CSV (one transfer per employee): beneficiary name, account
    number, IFSC, amount (net pay + reimbursements), narration. Held
    salaries and employees without bank details are left out."""
    if run.status not in RELEASED_STATES:
        raise WorkspaceError("Lock the payroll run before downloading the bank file.")
    holds = {h.slip_id for h in db.scalars(select(models.PayrollSalaryHold).where(
        models.PayrollSalaryHold.payroll_run_id == run.id, models.PayrollSalaryHold.released_at.is_(None)))}
    narration = f"SALARY {calendar.month_abbr[run.period_month].upper()} {run.period_year}"
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(["Beneficiary Name", "Account Number", "IFSC", "Amount", "Narration", "Employee Code",
                "Bank Name"])
    rows = held_n = missing = 0
    total = 0.0
    for slip, emp in db.execute(select(models.SalarySlip, models.Employee)
                                .join(models.Employee, models.Employee.id == models.SalarySlip.employee_id)
                                .where(models.SalarySlip.payroll_run_id == run.id)
                                .order_by(models.Employee.first_name, models.Employee.id)).all():
        amount = round(float(slip.net_pay or 0) + float(slip.reimbursements_total or 0), 2)
        if amount <= 0:
            continue
        if run.status == pp.RUN_PAID and slip.status == "paid":
            continue  # already paid: a paid run's file lists only the salaries still to pay
        if slip.id in holds:
            held_n += 1
            continue
        if not _bank_ok(emp):
            missing += 1
            continue
        w.writerow([_csv_cell((emp.bank_account_holder or _name(emp))[:70]), _csv_cell(emp.bank_account_no.strip()),
                    _csv_cell(emp.bank_ifsc.strip().upper()), f"{amount:.2f}", narration,
                    _csv_cell(emp.employee_code), _csv_cell(emp.bank_name or "")])
        rows += 1
        total += amount
    return buf.getvalue(), {"rows": rows, "total": round(total, 2), "held": held_n, "missing_bank": missing}


STATUTORY_KINDS = {
    "tds": ("Income tax (TDS)", "Challan ITNS 281", "7th of the next month (30 April for March)"),
    "pf": ("Provident Fund", "EPF ECR", "15th of the next month"),
    "esi": ("Employees' State Insurance", "ESI challan", "15th of the next month"),
    "pt": ("Professional Tax", "State PT return", "20th of the next month (default; varies by state)"),
}


def statutory_due_date(kind: str, year: int, month: int) -> datetime.date:
    ny, nm = (year + 1, 1) if month == 12 else (year, month + 1)
    if kind == "tds":
        return datetime.date(ny, 4, 30) if month == 3 else datetime.date(ny, nm, 7)
    return datetime.date(ny, nm, 20 if kind == "pt" else 15)


def statutory_settings(db: Session, company_id: uuid.UUID, today: datetime.date) -> dict:
    row = db.get(models.CompanySettings, company_id)
    flags = statutory_rules.company_flags(row)
    rules = statutory_rules.Rules.load(db, company_id)
    custom = list(db.scalars(select(models.StatutoryRule).where(
        models.StatutoryRule.company_id == company_id).order_by(models.StatutoryRule.effective_from.desc())))
    company = db.get(models.Company, company_id)
    states = [{"name": s.name, "note": s.note, "frequency": s.frequency}
              for s in sorted(statutory_rules.PT_STATES.values(), key=lambda s: s.name)]
    return {
        **flags,
        "lop_deduction_enabled": bool(getattr(row, "lop_deduction_enabled", False)) if row is not None else False,
        "lop_day_basis": flags["lop_day_basis"],
        "pf_ceiling_in_force": rules.pf_ceiling(today, flags["pf_wage_ceiling"]),
        "pf_ceiling_government": rules.value("PF_WAGE_CEILING", today),
        "rules": rules.current_table(today),
        "custom_rules": [{"id": r.id, "code": r.code, "label": statutory_rules.CODE_LABELS.get(r.code, r.code),
                          "value": float(r.value) if r.value is not None else None,
                          "effective_from": r.effective_from, "note": r.note} for r in custom if r.code in statutory_rules.DEFAULTS],
        "pt_states": states,
        "company_state": getattr(company, "state", None),
    }


def update_statutory_settings(db: Session, company_id: uuid.UUID, user_id, changes: dict) -> None:
    row = db.get(models.CompanySettings, company_id)
    if row is None:
        raise WorkspaceError("Company settings are not set up yet.", 409)
    if changes.get("pt_enabled") and not (changes.get("pt_state") or row.pt_state):
        raise WorkspaceError("Choose the Professional Tax state first.", 422)
    if changes.get("pt_state") and changes["pt_state"].strip().lower() not in statutory_rules.PT_STATES:
        raise WorkspaceError("Professional Tax rules for that state are not built in. Leave Professional Tax off "
                             "or pick a listed state.", 422)
    for k, v in changes.items():
        setattr(row, k, v)
    crud.create_audit_log(db, company_id, user_id, "update", "statutory_settings", company_id,
                          changes={k: str(v) for k, v in changes.items()})
    db.flush()


def add_statutory_rule(db: Session, company_id: uuid.UUID, user_id, code: str, value: float,
                       effective_from: datetime.date, note: str | None):
    if code not in statutory_rules.DEFAULTS:
        raise WorkspaceError("Unknown statutory rule.", 422)
    if code in statutory_rules.RATE_CODES and not (0 <= value <= 1):
        raise WorkspaceError("A rate is a fraction between 0 and 1 (12% = 0.12).", 422)
    if code not in statutory_rules.RATE_CODES and value <= 0:
        raise WorkspaceError("A ceiling must be more than 0.", 422)
    r = models.StatutoryRule(id=uuid.uuid4(), company_id=company_id, code=code, value=value,
                             effective_from=effective_from, note=(note or None), created_by=user_id)
    db.add(r)
    crud.create_audit_log(db, company_id, user_id, "create", "statutory_rule", r.id,
                          changes={"code": code, "value": str(value), "from": str(effective_from)})
    db.flush()
    return r


def delete_statutory_rule(db: Session, company_id: uuid.UUID, user_id, rule_id) -> None:
    r = db.get(models.StatutoryRule, rule_id)
    if r is None or r.company_id != company_id:
        raise WorkspaceError("Rule not found.", 404)
    db.delete(r)
    crud.create_audit_log(db, company_id, user_id, "delete", "statutory_rule", rule_id, changes={"code": r.code})
    db.flush()


def statutory(db: Session, run: models.PayrollRun, today: datetime.date) -> dict:
    data = RunData(db, run, with_prev=False)
    emp_share: dict = defaultdict(float)
    er_share: dict = defaultdict(float)
    for lines in data.lines.values():
        for c, a in lines:
            kind = stat_kind(c)
            if kind is None:
                continue
            if c.component_type == "benefit":
                er_share[kind] += a
            else:
                emp_share[kind] += a
    filings = _safe(db, lambda: {f.kind: f for f in db.scalars(select(models.PayrollStatutoryFiling).where(
        models.PayrollStatutoryFiling.payroll_run_id == run.id))}, {})
    names = user_names(db, [f.filed_by for f in filings.values()])
    items = []
    for kind, (label, form, rule) in STATUTORY_KINDS.items():
        due = statutory_due_date(kind, run.period_year, run.period_month)
        amount = _money(emp_share[kind] + er_share[kind])
        f = filings.get(kind)
        if f is not None:
            status = "filed"
        elif amount <= 0:
            status = "not_applicable"
        else:
            status = "overdue" if today > due else "due"
        items.append({"kind": kind, "label": label, "form": form, "due_date": due, "due_rule": rule,
                      "amount": amount, "employee_share": _money(emp_share[kind]),
                      "employer_share": _money(er_share[kind]), "applicable": amount > 0, "status": status,
                      "filed_on": f.filed_on if f else None, "reference": f.reference if f else None,
                      "filed_by_name": names.get(f.filed_by) if f else None})
    notes = ["Due dates are the statutory deadlines: TDS by the 7th of the next month (30 April for March), PF and "
             "ESI by the 15th. Professional Tax uses the 20th by default; it varies by state.",
             "Employer PF / ESI are the run's employer-contribution (benefit) lines; payroll adds no employer "
             "share that the salary structure does not have."]
    return {"run_id": run.id, "period_label": period_label(run.period_year, run.period_month),
            "items": items, "notes": notes}


def mark_statutory_filed(db: Session, run: models.PayrollRun, user_id, kind: str, filed: bool,
                         reference: str | None, filed_on: datetime.date | None, today: datetime.date) -> None:
    if kind not in STATUTORY_KINDS:
        raise WorkspaceError("Unknown statutory item.", 404)
    if run.status not in RELEASED_STATES:
        raise WorkspaceError("Lock the payroll run before marking statutory payments filed.")
    row = db.scalar(select(models.PayrollStatutoryFiling).where(
        models.PayrollStatutoryFiling.payroll_run_id == run.id, models.PayrollStatutoryFiling.kind == kind))
    amount = next(i["amount"] for i in statutory(db, run, today)["items"] if i["kind"] == kind)
    if filed:
        if row is None:
            row = models.PayrollStatutoryFiling(id=uuid.uuid4(), company_id=run.company_id, payroll_run_id=run.id,
                                                kind=kind)
            db.add(row)
        row.amount, row.reference = amount, (reference or "").strip() or None
        row.filed_on, row.filed_by = filed_on or today, user_id
        row.filed_at = datetime.datetime.now(datetime.timezone.utc)
    elif row is not None:
        db.delete(row)
    db.flush()
    audit_run(db, run, user_id, "statutory_filed", {"kind": kind, "label": STATUTORY_KINDS[kind][0],
                                                    "filed": filed, "reference": (reference or None)})


# ── current salaries ────────────────────────────────────────────────────────

def current_assignments(db: Session, company_id: uuid.UUID, today: datetime.date) -> list[dict]:
    """Each employee's current salary: their latest assignment that has
    started (one query, one row per employee). Used to show "what they earn
    now" next to the assign grid instead of a blank box."""
    A = models.SalaryStructureAssignment
    rows = db.execute(
        select(A.employee_id, A.structure_id, models.SalaryStructure.name, A.annual_ctc, A.base_amount, A.from_date)
        .join(models.SalaryStructure, models.SalaryStructure.id == A.structure_id)
        .join(models.Employee, models.Employee.id == A.employee_id)
        .where(models.Employee.company_id == company_id, A.from_date <= today)
        .distinct(A.employee_id)
        .order_by(A.employee_id, A.from_date.desc(), A.created_at.desc())
    ).all()
    return [{"employee_id": r.employee_id, "structure_id": r.structure_id, "structure_name": r.name,
             "annual_ctc": float(r.annual_ctc) if r.annual_ctc is not None else None,
             "monthly_base": float(r.base_amount) if r.base_amount is not None else None,
             "from_date": r.from_date} for r in rows]


# ── salary structure preview ────────────────────────────────────────────────

def _rule(line, comp) -> str:
    if comp.calc_type == "stat_pf" and line.percent_of not in ("ctc", "basic", "balance"):
        return "12% of PF wage (automatic)"
    if comp.calc_type == "stat_esi":
        return "0.75% of gross while gross is within ₹21,000 (automatic)"
    if comp.calc_type == "var_annual":
        return "Annual variable pay (paid when confirmed)"
    if line.percent_of == "ctc":
        return f"{float(line.percent or 0):g}% of CTC"
    if line.percent_of == "basic":
        return f"{float(line.percent or 0):g}% of Basic"
    if line.percent_of == "balance":
        return "Balance of CTC"
    return "Fixed amount"


def preview_lines(db: Session, company_id: uuid.UUID, raw_lines: list[dict]) -> list:
    """Unsaved structure lines as engine-compatible objects (no DB rows)."""
    comps = _components(db, company_id)
    out = []
    for raw in raw_lines:
        comp = comps.get(raw["component_id"])
        if comp is None:
            raise WorkspaceError("Unknown salary component in the structure lines.", 422)
        out.append(SimpleNamespace(component=comp, component_id=comp.id, percent_of=raw.get("percent_of"),
                                   percent=raw.get("percent"), amount=raw.get("amount")))
    return out


def structure_breakup(lines: list, annual_ctc: float, *, pf_ceiling: float, auto_tds: bool,
                      regime: str = "new", overrides=None, flags: dict | None = None,
                      pt_state: str | None = None, gender: str | None = None) -> dict:
    from .payroll_rules import automatic_reason

    lines = _without_disabled(lines, flags)

    regime = tax_engine.normalise_regime(regime)
    monthly_ctc = annual_ctc / 12
    resolved = crud._resolve_structure_lines_monthly(lines, annual_ctc, overrides, pf_ceiling)
    components, employer = [], []
    gross = variable_annual = pf = esi = pt = tax_fixed = other = taxable = 0.0
    basic = None
    balance_amount = None
    has_pf_line = False
    for r in resolved:
        comp, line = r["component"], r["line"]
        amt = _money(r["amount"])
        kind = stat_kind(comp)
        if comp.calc_type == "var_annual":
            annual = _money(crud._var_annual_configured_monthly_amount(line, annual_ctc) * 12)
            variable_annual += annual
            components.append({"component_id": comp.id, "name": comp.name, "code": comp.code,
                               "component_type": comp.component_type, "rule": _rule(line, comp),
                               "monthly": _money(annual / 12), "yearly": annual, "is_balance": False,
                               "is_statutory": False})
            continue
        if comp.calc_type == "stat_pf":
            has_pf_line = True
        if comp.component_type == "earning":
            gross += amt
            if comp.is_taxable:
                taxable += amt
            if basic is None and line.percent_of == "ctc":
                basic = amt
            if line.percent_of == "balance":
                balance_amount = amt
        elif comp.component_type == "benefit":
            employer.append({"name": comp.name, "monthly": amt, "yearly": _money(amt * 12)})
        elif comp.component_type == "tax":
            tax_fixed += amt
        elif kind == "pf":
            pf += amt
        elif kind == "esi":
            esi += amt
        elif kind == "pt":
            pt += amt
        else:
            other += amt
        components.append({"component_id": comp.id, "name": comp.name, "code": comp.code,
                           "component_type": comp.component_type, "rule": _rule(line, comp), "monthly": amt,
                           "yearly": _money(amt * 12), "is_balance": line.percent_of == "balance",
                           "is_statutory": kind is not None or comp.calc_type in ("stat_pf", "stat_esi")})
    pt_auto = False
    if flags and flags.get("pt_enabled") and pt == 0:
        state = pt_state or flags.get("pt_state")
        est = statutory_rules.monthly_pt_estimate(state, gross, gender)
        if est > 0:
            pt, pt_auto = est, True
            components.append({"component_id": None, "name": f"Professional Tax ({state})", "code": "PT",
                               "component_type": "deduction", "rule": "By state slab", "monthly": est,
                               "yearly": _money(est * 12), "is_balance": False, "is_statutory": True})
    inputs = tax_engine.TaxInputs(regime=regime, gross_salary=taxable * 12, professional_tax=pt * 12)
    if regime == tax_engine.OLD_REGIME:
        inputs.section_80c = pf * 12
    annual_tax = tax_engine.compute_annual_tax(inputs).total_tax
    tds_estimate = float(tax_engine.monthly_tds(annual_tax, 0, 12))
    applied = tax_fixed > 0 or auto_tds
    tds = tax_fixed if tax_fixed > 0 else (tds_estimate if auto_tds else 0.0)
    total_ded = pf + esi + pt + tds + other
    employer_total = sum(e["monthly"] for e in employer)

    checks = []

    def check(key, ok, level, message):
        checks.append({"key": key, "ok": ok, "level": level, "message": message})

    ctc_pct = sum(float(l.percent or 0) for l in lines
                  if l.percent_of == "ctc" and l.component.component_type == "earning")
    if ctc_pct > 100.0001:
        check("percent_over_100", False, "error", f"Percent-of-CTC earnings add up to {ctc_pct:g}% -- they can't "
                                                  "exceed 100% of CTC.")
    balances = [l for l in lines if l.percent_of == "balance"]
    if len(balances) > 1:
        check("one_balance", False, "error", "Only one component can take the balance of CTC.")
    for l in lines:
        reason = automatic_reason(l.component.name, l.component.code)
        if reason:
            check("automatic_component", False, "error", f'"{l.component.name}" cannot be in a structure: {reason}')
    diff = gross - monthly_ctc
    if abs(diff) < 1:
        check("sums_to_ctc", True, "ok", f"Earnings add up to CTC ({inr(monthly_ctc)} a month).")
    elif diff < 0:
        check("sums_to_ctc", False, "warning",
              f"Earnings add up to {inr(gross)} a month, {inr(-diff)} short of CTC -- add a balancing component.")
    else:
        check("sums_to_ctc", False, "error", f"Earnings add up to {inr(gross)} a month, {inr(diff)} more than CTC.")
    if balances:
        before = gross - (balance_amount or 0)
        if before > monthly_ctc + 0.5:
            check("balance_non_negative", False, "error",
                  f"Other earnings already exceed CTC by {inr(before - monthly_ctc)}, so "
                  f"{balances[0].component.name} would be negative (it is set to 0).")
        else:
            check("balance_non_negative", True, "ok",
                  f"{balances[0].component.name} (balance) is {inr(balance_amount or 0)} a month.")
    if employer_total > 0:
        check("employer_on_top", True, "info",
              f"Employer contributions ({inr(employer_total)} a month) are paid on top of these earnings: cost to "
              f"company is {inr(gross + employer_total)} a month.")
    if gross > 0 and basic is not None:
        share = basic / gross * 100
        if share >= 50 - 0.05:
            check("wage_rule_50", True, "ok", f"Basic is {share:.0f}% of gross: meets the 50% wage rule "
                                              "(Code on Wages).")
        else:
            check("wage_rule_50", False, "warning",
                  f"Basic is {share:.0f}% of gross. Under the Code on Wages, allowances above 50% of pay count as "
                  "wages for PF and gratuity -- consider a higher Basic.")
    elif gross > 0:
        check("wage_rule_50", False, "warning", "No Basic (percent-of-CTC earning) found, so the 50% wage rule "
                                                "can't be checked.")
    if has_pf_line:
        if basic is not None and basic > pf_ceiling:
            check("pf_ceiling", True, "ok", f"PF uses the {inr(pf_ceiling)} wage ceiling ({inr(pf)} a month).")
        else:
            check("pf_ceiling", True, "ok", f"PF is 12% of Basic ({inr(pf)} a month), below the "
                                            f"{inr(pf_ceiling)} ceiling.")
    else:
        check("pf_ceiling", True, "info", "This structure has no PF line, so no PF is deducted.")
    if not applied and tds_estimate > 0:
        check("tds_off", True, "info", f"Automatic TDS is off: payroll deducts no TDS for this structure "
                                       f"(estimated liability {inr(tds_estimate)} a month).")
    take_home = gross - total_ded
    return {
        "annual_ctc": _money(annual_ctc), "monthly_ctc": _money(monthly_ctc), "components": components,
        "gross_monthly": _money(gross), "gross_yearly": _money(gross * 12), "variable_annual": _money(variable_annual),
        "deductions": {"employee_pf": _money(pf), "employee_esi": _money(esi), "professional_tax": _money(pt),
                       "tds": _money(tds), "other": _money(other), "total": _money(total_ded)},
        "tds_estimate_monthly": _money(tds_estimate), "tds_applied_in_payroll": applied, "regime": regime,
        "take_home_monthly": _money(take_home), "take_home_yearly": _money(take_home * 12),
        "employer_contributions": employer, "employer_contributions_monthly": _money(employer_total),
        "cost_to_company_monthly": _money(gross + employer_total), "checks": checks,
    }


def preview_assumptions(lines: list, auto_tds: bool, regime: str, flags: dict | None = None) -> list[str]:
    out = [f"TDS is estimated for the {regime} tax regime with the standard deduction and no declarations; "
           "payroll uses each employee's regime, declarations and year-to-date pay."]
    if not auto_tds:
        out.append("Automatic TDS is off in payroll settings: payroll deducts TDS only when the structure has a "
                   "fixed tax line.")
    pt_auto = bool(flags and flags.get("pt_enabled") and not any(stat_kind(l.component) == "pt" for l in lines))
    if pt_auto:
        out.append("Professional Tax follows the state slab of the employee's branch (company state when no "
                   "branch state), switched on in Statutory settings.")
    elif not any(stat_kind(l.component) == "pt" for l in lines):
        out.append("Professional Tax is off for your company (Statutory settings), so none is deducted.")
    else:
        out.append("Professional Tax is the structure's fixed Professional Tax amount.")
    if any(l.component.calc_type == "var_annual" for l in lines):
        out.append("Variable pay is an annual entitlement paid only when confirmed; it is not in monthly gross.")
    if any(l.component.component_type == "benefit" for l in lines):
        out.append("Employer contributions (benefit lines) are paid on top of the earnings that make up CTC.")
    return out


def _branch_state(emp) -> str | None:
    """State of the employee's branch (None when no branch / no state)."""
    branch = getattr(emp, "branch", None)
    return (branch.state or None) if branch is not None else None


def company_flags(db: Session, company_id: uuid.UUID) -> dict:
    """The company's statutory profile (which schemes it runs)."""
    return statutory_rules.company_flags(db.get(models.CompanySettings, company_id))


def _without_disabled(lines: list, flags: dict | None) -> list:
    """Structure lines minus the PF / ESI the company does not run."""
    if not flags:
        return lines
    out = []
    for l in lines:
        ct = l.component.calc_type
        if ct == "stat_pf" and not flags.get("pf_enabled", True):
            continue
        if ct == "stat_esi" and not flags.get("esi_enabled", True):
            continue
        out.append(l)
    return out


def company_payroll_settings(db: Session, company_id: uuid.UUID) -> tuple[float, bool]:
    row = db.get(models.CompanySettings, company_id)
    today = crud.company_today(db, company_id)
    flags = statutory_rules.company_flags(row)
    ceiling = statutory_rules.Rules.load(db, company_id).pf_ceiling(today, flags["pf_wage_ceiling"])
    auto = bool(getattr(row, "auto_tds_estimate_enabled", False)) if row is not None else False
    return ceiling, auto


# ── structure employee counts / recommendation ──────────────────────────────

def structure_employee_counts(db: Session, company_id: uuid.UUID, today: datetime.date) -> dict:
    """{structure_id: active employees whose current (else next) salary
    assignment uses it} -- one query."""
    a = models.SalaryStructureAssignment
    rn = func.row_number().over(
        partition_by=a.employee_id,
        order_by=(case((a.from_date <= today, 0), else_=1), a.from_date.desc(), a.created_at.desc())).label("rn")
    sub = (select(a.employee_id, a.structure_id, rn)
           .join(models.Employee, models.Employee.id == a.employee_id)
           .where(models.Employee.company_id == company_id, models.Employee.is_active.is_(True))).subquery()
    return dict(db.execute(select(sub.c.structure_id, func.count()).where(sub.c.rn == 1)
                           .group_by(sub.c.structure_id)).all())


def recommend_structure(structures: list, counts: dict, emp: models.Employee):
    """Active structure whose tags all match the employee (designation >
    department > branch), else the untagged one most people use."""
    best, best_key = None, None
    for s in structures:
        if not s.is_active:
            continue
        tags = ((s.designation_id, emp.designation_id, 3), (s.department_id, emp.department_id, 2),
                (s.branch_id, emp.branch_id, 1))
        if any(t is not None and t != v for t, v, _w in tags):
            continue
        key = (sum(w for t, _v, w in tags if t is not None), counts.get(s.id, 0), s.name)
        if best_key is None or key > best_key:
            best, best_key = s, key
    return best


# ── assignment preview / bulk ───────────────────────────────────────────────

def _arrears_estimate(db: Session, company_id, emp: models.Employee, from_date: datetime.date,
                      new_monthly_regular: float, frozen_runs: list, slips: dict, comps: dict,
                      lines_by_slip: dict, lop_basis: str = "calendar") -> list[dict]:
    """Back pay a back-dated assignment creates for already-locked periods
    (paid in the next run, like the engine's H-12 arrears). An estimate:
    calendar-day overlap; the engine uses working days and LOP."""
    out = []
    for run in frozen_runs:
        if run.to_date < from_date:
            continue
        slip = slips.get((run.id, emp.id))
        if slip is None:
            # No payslip that month (salary set up after payroll closed): the
            # whole month is owed, paid as arrears in the next run.
            days = (run.to_date - run.from_date).days + 1
            start = max(from_date, run.from_date, emp.date_of_joining or run.from_date)
            amount = round(new_monthly_regular * (max(0, (run.to_date - start).days + 1) / days), 2)
            if amount >= 1:
                out.append({"run_id": run.id, "period_label": period_label(run.period_year, run.period_month),
                            "amount": amount})
            continue
        original = sum(a for c, a in lines_by_slip.get(slip.id, [])
                       if c.component_type == "earning" and c.calc_type != "var_annual"
                       and (c.code or "").upper() not in (NON_REGULAR_CODES | {"CONTRACT-FEE"}))
        days = (run.to_date - run.from_date).days + 1
        start = max(from_date, run.from_date, emp.date_of_joining or run.from_date)
        frac = max(0, (run.to_date - start).days + 1) / days
        if slip.payable_days is not None and float(slip.working_days or 0) > 0:
            wd_, lop_ = float(slip.working_days), float(slip.lop_days or 0)
            div_ = statutory_rules.lop_divisor(lop_basis, wd_, days)
            ratio = max(0.0, (float(slip.payable_days) + lop_) / wd_ - lop_ / div_)
        else:
            ratio = 1.0
        amount = round((new_monthly_regular * ratio - original) * frac, 2)
        if abs(amount) >= 1:
            out.append({"run_id": run.id, "period_label": period_label(run.period_year, run.period_month),
                        "amount": amount})
    return out


def assignment_preview(db: Session, company_id: uuid.UUID, rows: list, today: datetime.date) -> list[dict]:
    emp_ids = list({r.employee_id for r in rows})
    people = {e.id: (e, dept, desig) for e, dept, desig in db.execute(
        select(models.Employee, models.Department.name, models.Designation.name)
        .outerjoin(models.Department, models.Department.id == models.Employee.department_id)
        .outerjoin(models.Designation, models.Designation.id == models.Employee.designation_id)
        .where(models.Employee.id.in_(emp_ids), models.Employee.company_id == company_id)).all()}
    structures = list(db.scalars(select(models.SalaryStructure)
                                 .options(selectinload(models.SalaryStructure.lines)
                                          .selectinload(models.SalaryStructureLine.component))
                                 .where(models.SalaryStructure.company_id == company_id)))
    by_id = {s.id: s for s in structures}
    active = [s for s in structures if s.is_active]
    counts = structure_employee_counts(db, company_id, today)
    pf_ceiling, auto_tds = company_payroll_settings(db, company_id)
    flags = company_flags(db, company_id)
    assignments: dict = defaultdict(list)
    for a in db.scalars(select(models.SalaryStructureAssignment).where(
            models.SalaryStructureAssignment.employee_id.in_(emp_ids))):
        assignments[a.employee_id].append(a)
    frozen = list(db.scalars(select(models.PayrollRun).where(
        models.PayrollRun.company_id == company_id, models.PayrollRun.status.in_(tuple(RELEASED_STATES)),
        models.PayrollRun.to_date >= min((r.from_date or today) for r in rows))
        .order_by(models.PayrollRun.period_year, models.PayrollRun.period_month)))
    frozen = frozen[-12:]
    slips, lines_by_slip = {}, defaultdict(list)
    if frozen:
        comps = _components(db, company_id)
        for s in db.scalars(select(models.SalarySlip).where(
                models.SalarySlip.payroll_run_id.in_([r.id for r in frozen]),
                models.SalarySlip.employee_id.in_(emp_ids))):
            slips[(s.payroll_run_id, s.employee_id)] = s
        if slips:
            for slip_id, comp_id, amount in db.execute(
                    select(models.SalarySlipLine.slip_id, models.SalarySlipLine.component_id,
                           models.SalarySlipLine.amount)
                    .where(models.SalarySlipLine.slip_id.in_([s.id for s in slips.values()]))):
                if comp_id in comps:
                    lines_by_slip[slip_id].append((comps[comp_id], float(amount or 0)))
    else:
        comps = {}

    seen = set()
    out = []
    for i, r in enumerate(rows):
        row = {"index": i, "employee_id": r.employee_id, "employee": None, "status": "ready", "message": None,
               "warnings": [], "annual_ctc": r.annual_ctc, "from_date": r.from_date or today, "arrears": [],
               "arrears_total": 0.0}
        out.append(row)
        found = people.get(r.employee_id)
        if found is None:
            row.update(status="error", message="Employee not found.")
            continue
        emp, dept, desig = found
        row.update(employee={"id": emp.id, "name": _name(emp), "code": emp.employee_code}, department=dept,
                   designation=desig, employment_type=emp.employment_type, date_of_joining=emp.date_of_joining)
        rec = recommend_structure(active, counts, emp)
        row.update(recommended_structure_id=rec.id if rec else None,
                   recommended_structure_name=rec.name if rec else None)
        if emp.id in seen:
            row.update(status="error", message="This employee appears more than once.")
            continue
        seen.add(emp.id)
        if not emp.is_active:
            row.update(status="error", message="This employee is not active.")
            continue
        if pp.is_rate_paid(emp):
            row.update(status="not_needed", message="Paid from the rate card (hourly / daily rate), not a salary "
                                                    "structure.")
            continue
        current = pp.current_assignment(db, emp.id, today) if assignments.get(emp.id) else None
        if current is not None:
            st = by_id.get(current.structure_id)
            row["current"] = {"structure_id": current.structure_id, "structure_name": st.name if st else None,
                              "annual_ctc": _money(current.annual_ctc), "from_date": current.from_date}
        if (r.from_date is None and current is None and emp.date_of_joining
                and emp.date_of_joining < today):
            # A first salary starts the day the person joined, not "today",
            # so the months already worked are paid.
            row["from_date"] = emp.date_of_joining
        structure = by_id.get(r.structure_id) if r.structure_id else rec
        if structure is None:
            row.update(status="error", message="Salary structure not found." if r.structure_id
                       else "Choose a salary structure.")
            continue
        row.update(structure_id=structure.id, structure_name=structure.name)
        if not structure.is_active:
            row.update(status="error", message="This salary structure is inactive.")
            continue
        if not structure.lines:
            row.update(status="error", message="This salary structure has no components.")
            continue
        if r.annual_ctc is None:
            row.update(status="error", message="Enter the annual CTC.")
            continue
        from_date = row["from_date"]
        if emp.date_of_joining and from_date < emp.date_of_joining:
            row["warnings"].append(f"Effective date is before the joining date ({_day(emp.date_of_joining)}); "
                                   "pay starts from the joining date.")
        later = [a for a in assignments.get(emp.id, []) if a.from_date > from_date]
        if later:
            nxt = min(later, key=lambda a: a.from_date)
            row["warnings"].append(f"A later salary from {_day(nxt.from_date)} ({inr(float(nxt.annual_ctc or 0))} a "
                                   "year) already exists; this one applies only until then.")
        regime = emp.tax_regime or "new"
        b = structure_breakup(structure.lines, float(r.annual_ctc), pf_ceiling=pf_ceiling, auto_tds=auto_tds, flags=flags,
                              regime=regime, pt_state=_branch_state(emp), gender=emp.gender)
        row.update(breakup=b, gross_monthly=b["gross_monthly"], take_home_monthly=b["take_home_monthly"])
        errors = [c for c in b["checks"] if c["level"] == "error"]
        if errors:
            row.update(status="error", message=errors[0]["message"])
            continue
        start = max(from_date, emp.date_of_joining or from_date)
        days = calendar.monthrange(start.year, start.month)[1]
        if start.day > 1:
            row["first_month"] = {"period_label": period_label(start.year, start.month),
                                  "paid_days": days - start.day + 1, "days_in_month": days}
        regular = sum(c["monthly"] for c in b["components"] if c["component_type"] == "earning"
                      and "variable" not in c["rule"].lower())
        arrears = _arrears_estimate(db, company_id, emp, from_date, regular, frozen, slips, comps, lines_by_slip,
                                    flags["lop_day_basis"])
        row.update(arrears=arrears, arrears_total=_money(sum(a["amount"] for a in arrears)))
        if arrears:
            row["warnings"].append(f"Arrears of about {inr(row['arrears_total'])} for locked months are added to "
                                   "the next payroll run.")
    return out


def assignment_bulk_save(db: Session, company_id: uuid.UUID, user_id, rows: list, today: datetime.date) -> list:
    preview = assignment_preview(db, company_id, rows, today)
    saved = []
    for row in preview:
        if row["status"] != "ready":
            if row["status"] == "not_needed":
                row["status"] = "skipped"
            continue
        try:
            with db.begin_nested():
                a = crud.create_salary_structure_assignment(db, row["employee_id"], row["structure_id"],
                                                            row["from_date"], float(row["annual_ctc"]))
                crud.create_audit_log(db, company_id, user_id, "create", "salary_structure_assignment", a.id,
                                      changes={"source": "bulk_assign", "annual_ctc": str(row["annual_ctc"]),
                                               "from_date": row["from_date"].isoformat()})
        except ValueError as exc:
            row.update(status="error", message=str(exc))
            continue
        row.update(status="saved", assignment_id=a.id)
        saved.append(row)
    for row in saved:
        emp = db.get(models.Employee, row["employee_id"])
        if crud.get_superseding_assignment(db, emp.id, row["from_date"], row["assignment_id"]) is None:
            emp.annual_ctc = int(row["annual_ctc"])
        crud.resync_draft_payroll_runs(db, company_id, emp.id, row["from_date"])
    return preview


# ── employee self-service ───────────────────────────────────────────────────

def _fy_label(start_year: int) -> str:
    return f"{start_year}-{str(start_year + 1)[-2:]}"


def my_pay(db: Session, employee: models.Employee, fy_start_year: int | None = None) -> dict:
    company = db.get(models.Company, employee.company_id)
    today = crud.company_today(db, employee.company_id)
    cur_fy_start, _ = crud._fiscal_year_window(company, today)
    fy_start_year = fy_start_year or cur_fy_start.year
    fy_from = datetime.date(fy_start_year, company.fiscal_year_start_month if company else 4, 1)
    fy_to = crud._fiscal_year_window(company, fy_from)[1]

    released = db.execute(
        select(models.SalarySlip, models.PayrollRun)
        .join(models.PayrollRun, models.PayrollRun.id == models.SalarySlip.payroll_run_id)
        .where(models.SalarySlip.employee_id == employee.id, models.PayrollRun.company_id == employee.company_id,
               models.PayrollRun.status.in_(tuple(RELEASED_STATES)))
        .order_by(models.PayrollRun.period_year.desc(), models.PayrollRun.period_month.desc())).all()
    fys = sorted({crud._fiscal_year_window(company, run.to_date)[0].year for _s, run in released}, reverse=True)
    if cur_fy_start.year not in fys:
        fys.insert(0, cur_fy_start.year)
    in_fy = [(s, run) for s, run in released if fy_from <= run.to_date <= fy_to]
    comps = _components(db, employee.company_id)
    line_rows: dict = defaultdict(list)
    if in_fy:
        for slip_id, comp_id, amount in db.execute(
                select(models.SalarySlipLine.slip_id, models.SalarySlipLine.component_id, models.SalarySlipLine.amount)
                .where(models.SalarySlipLine.slip_id.in_([s.id for s, _r in in_fy]))):
            if comp_id in comps:
                line_rows[slip_id].append((comps[comp_id], float(amount or 0)))

    def slip_row(s, run):
        return {"slip_id": s.id, "period_label": period_label(run.period_year, run.period_month),
                "year": run.period_year, "month": run.period_month, "gross": _money(s.gross_pay),
                "deductions": _money(s.total_deductions), "net": _money(s.net_pay),
                "reimbursements": _money(s.reimbursements_total),
                "total_payable": _money(float(s.net_pay) + float(s.reimbursements_total or 0)),
                "paid_days": float(s.payable_days) if s.payable_days is not None else None,
                "working_days": float(s.working_days or 0), "lop_days": float(s.lop_days or 0),
                "days_in_month": calendar.monthrange(run.period_year, run.period_month)[1],
                "status": "paid" if run.status == pp.RUN_PAID else "released",
                "pay_date": run.paid_at.date() if run.paid_at else run.to_date}

    ytd = {"gross": 0.0, "deductions": 0.0, "net": 0.0, "tds": 0.0, "employee_pf": 0.0, "professional_tax": 0.0,
           "employer_contributions": 0.0, "payslips": len(in_fy)}
    for s, _run in in_fy:
        ytd["gross"] += float(s.gross_pay)
        ytd["deductions"] += float(s.total_deductions)
        ytd["net"] += float(s.net_pay)
        for c, a in line_rows.get(s.id, []):
            k = stat_kind(c)
            if c.component_type == "benefit":
                ytd["employer_contributions"] += a
            elif k == "tds":
                ytd["tds"] += a
            elif k == "pf":
                ytd["employee_pf"] += a
            elif k == "pt":
                ytd["professional_tax"] += a
    ytd = {k: (_money(v) if isinstance(v, float) else v) for k, v in ytd.items()}

    latest = None
    if released:
        s, run = released[0]
        latest = slip_row(s, run)
        cmp = compare_slip(db, s, run, released_only=True)
        latest["change"] = {"previous_net": cmp["totals"]["net"]["previous"],
                            "amount": cmp["totals"]["net"]["change"], "pct": cmp["change_pct"],
                            "why": cmp["why"], "reasons": cmp["reasons"][:3],
                            "previous_period_label": cmp["previous_period_label"]}

    ctc = None
    assignment = pp.current_assignment(db, employee.id, today)
    decl = db.scalar(select(models.TaxDeclaration).where(
        models.TaxDeclaration.employee_id == employee.id,
        models.TaxDeclaration.fiscal_year.in_((_fy_label(cur_fy_start.year),
                                               f"{cur_fy_start.year}-{cur_fy_start.year + 1}")))
        .order_by(models.TaxDeclaration.id.desc()).limit(1))
    regime = tax_engine.normalise_regime(decl.tax_regime if decl else employee.tax_regime)
    has_pf = False
    if assignment is not None and assignment.annual_ctc is not None and not pp.is_rate_paid(employee):
        structure = db.get(models.SalaryStructure, assignment.structure_id)
        lines = db.scalars(select(models.SalaryStructureLine).options(
            selectinload(models.SalaryStructureLine.component)).where(
            models.SalaryStructureLine.structure_id == assignment.structure_id)).all()
        if lines:
            pf_ceiling, auto_tds = company_payroll_settings(db, employee.company_id)
            b = structure_breakup(lines, float(assignment.annual_ctc), pf_ceiling=pf_ceiling, auto_tds=auto_tds,
                                  flags=company_flags(db, employee.company_id),
                                  pt_state=_branch_state(employee), gender=employee.gender,
                                  regime=regime, overrides=crud.get_assignment_overrides_map(db, assignment.id))
            has_pf = any(c.component.calc_type == "stat_pf" or stat_kind(c.component) == "pf" for c in lines)
            ctc = {"annual_ctc": b["annual_ctc"], "monthly_ctc": b["monthly_ctc"],
                   "structure_name": structure.name if structure else None, "from_date": assignment.from_date,
                   "gross_monthly": b["gross_monthly"], "take_home_monthly": b["take_home_monthly"],
                   "employee_pf": b["deductions"]["employee_pf"], "employee_esi": b["deductions"]["employee_esi"],
                   "professional_tax": b["deductions"]["professional_tax"], "tds": b["deductions"]["tds"],
                   "other_deductions": b["deductions"]["other"],
                   "employer_contributions": b["employer_contributions_monthly"],
                   "employer_contribution_lines": b["employer_contributions"],
                   "cost_to_company_monthly": b["cost_to_company_monthly"], "regime": regime,
                   "components": b["components"]}

    todos = []
    if decl is None:
        todos.append({"key": "tax_declaration", "title": "Declare your investments",
                      "detail": f"So the right tax is deducted for {_fy_label(cur_fy_start.year)}.",
                      "action": {"label": "Declare", "route": "payroll/my-pay/tax-declaration"}})
    if decl is None and not employee.tax_regime:
        todos.append({"key": "tax_regime", "title": "Confirm your tax regime",
                      "detail": "The new regime is used by default.",
                      "action": {"label": "Choose regime", "route": "payroll/my-pay/tax-declaration"}})
    if has_pf and not (employee.uan or "").strip():
        todos.append({"key": "uan", "title": "Add your UAN",
                      "detail": "Your PF account number (UAN) is not on file.",
                      "action": {"label": "Update profile", "route": "profile/payroll"}})
    if not _bank_ok(employee):
        todos.append({"key": "bank_account", "title": "Add your bank account",
                      "detail": "Without it your salary is held after payroll is locked.",
                      "action": {"label": "Update profile", "route": "profile/payroll"}})

    pending = db.scalar(select(models.PayrollRun).where(
        models.PayrollRun.company_id == employee.company_id,
        models.PayrollRun.status.in_((pp.RUN_GENERATED, pp.RUN_APPROVED)))
        .order_by(models.PayrollRun.period_year.desc(), models.PayrollRun.period_month.desc()).limit(1))
    pending_run = None
    if pending is not None:
        pending_run = {"period_label": period_label(pending.period_year, pending.period_month),
                       "status": "processing",
                       "message": f"Your {calendar.month_name[pending.period_month]} payslip will appear after "
                                  "payroll is locked."}
    empty = None
    if not released:
        if assignment is None and not pp.is_rate_paid(employee):
            empty = {"reason": "no_salary", "message": "HR hasn't assigned your salary structure yet."}
        elif pending_run is not None:
            empty = {"reason": "processing", "message": pending_run["message"]}
        else:
            empty = {"reason": "no_payslips", "message": "Payslips appear here once payroll is published."}
    return {
        "employee": {"id": employee.id, "name": _name(employee), "code": employee.employee_code},
        "fy": {"start_year": fy_start_year, "label": _fy_label(fy_start_year), "from_date": fy_from,
               "to_date": fy_to},
        "financial_years": [{"start_year": y, "label": _fy_label(y)} for y in fys],
        "latest": latest, "ctc": ctc, "ytd": ytd,
        "payslips": [slip_row(s, run) for s, run in in_fy],
        "todos": todos, "empty_state": empty, "pending_run": pending_run,
    }


# ── payslip template gallery / preview ──────────────────────────────────────

PREVIEW_OPTIONS = [
    {"key": "show_logo", "label": "Company logo", "default": True},
    {"key": "show_paid_days", "label": "Paid days and loss of pay", "default": True},
    {"key": "show_ytd", "label": "Year-to-date totals", "default": True},
    {"key": "show_employer_contributions", "label": "Employer contributions (PF)", "default": True},
    {"key": "show_leave_balance", "label": "Leave balance", "default": False},
    {"key": "pan_password", "label": "Protect PDF with employee's PAN", "default": False},
]

FORM_V_FIELDS = [
    ("establishment", "Establishment name", ("company_name",)),
    ("employee_name", "Employee name", ("employee_name",)),
    ("designation", "Designation", ("designation",)),
    ("uan", "UAN", ("uan", "uan_masked")),
    ("bank_account", "Bank account", ("bank_account_no", "account_number", "bank_account_masked")),
    ("wage_period", "Wage period", ("pay_period",)),
    ("attendance", "Attendance / days worked", ("paid_days", "working_days", "payable_days", "lop_days")),
    ("earnings", "Earnings", ("earnings_rows", "earnings_rows_ytd")),
    ("gross", "Gross wages", ("gross_salary", "gross_earnings")),
    ("deductions", "Deductions", ("deductions_rows", "deductions_rows_ytd", "total_deductions", "deductions")),
    ("net", "Net wages", ("net_salary", "net_payable", "take_home_pay", "total_payable")),
]

_TRANSPARENT_PIXEL = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"


def template_gallery(db: Session, company: models.Company) -> dict:
    from . import template_design_layouts as L
    from .template_designs_more import PAYSLIP_THEMES

    features = {"standard": ["Paid days and LOP", "Year-to-date columns", "Net pay in words"],
                "corporate": ["Blue header band", "Year-to-date columns", "Paid days and LOP"],
                "minimal": ["Black and white, prints well", "Year-to-date columns"],
                "emerald": ["Highlighted net-pay card", "Year-to-date columns"]}
    layouts = [{"key": t["key"], "name": t["name"], "description": t["description"],
                "features": features.get(t["key"], []), "html_body": L.PAYSLIP_LAYOUT, "css_styles": t["css"],
                "form_v": form_v_check(L.PAYSLIP_LAYOUT, None)} for t in PAYSLIP_THEMES]
    templates = crud.list_payslip_html_templates(db, company.id)
    active = next((t for t in templates if t.is_active), None)
    return {
        "layouts": layouts,
        "templates": [{"id": t.id, "name": t.name, "is_active": t.is_active, "version": t.version,
                       "updated_at": t.updated_at, "form_v": form_v_check(t.html_body, None)} for t in templates],
        "active_template_id": active.id if active else None,
        "options": PREVIEW_OPTIONS,
        "notice": "Changes apply to payslips generated from now on; published payslips stay as they are.",
    }


def form_v_check(html_body: str, employee: models.Employee | None) -> dict:
    missing = [{"key": key, "label": label} for key, label, tokens in FORM_V_FIELDS
               if not any("{{" + t + "}}" in html_body or "{{ " + t + " }}" in html_body for t in tokens)]
    warnings = []
    if employee is not None:
        if not (employee.uan or "").strip():
            warnings.append("This employee has no UAN on file.")
        if not (employee.bank_account_no or "").strip():
            warnings.append("This employee has no bank account on file.")
    if missing:
        msg = "Form V (Code on Wages wage slip) also needs: " + ", ".join(m["label"] for m in missing) + "."
    else:
        msg = "Compliance check passed: every field a wage slip needs (Code on Wages, Form V) is shown."
    return {"ok": not missing, "missing": missing, "data_warnings": warnings, "message": msg}


def _leave_balance_section(db: Session, employee: models.Employee) -> str:
    from . import template_rendering as tr

    rows = []
    for lt in db.scalars(select(models.LeaveType).where(models.LeaveType.company_id == employee.company_id)
                         .order_by(models.LeaveType.name).limit(8)):
        try:
            bal = crud.get_remaining_leave_balance(db, employee.id, lt)
        except Exception:  # noqa: BLE001 -- a policy edge case must not break the preview
            bal = None
        if bal is not None:
            rows.append(f"<tr><td style=\"padding:5px 8px\">{tr.html.escape(lt.name)}</td>"
                        f"<td style=\"padding:5px 8px;text-align:right\">{float(bal):g}</td></tr>")
    if not rows:
        return ""
    return ("<div class=\"payslip-leave no-break\" style=\"margin:12px 0 4px;font-size:12px\">"
            "<table style=\"width:100%;border-collapse:collapse\"><tr>"
            "<th style=\"background:#f4f5f6;text-align:left;padding:7px 8px\">Leave balance</th>"
            "<th style=\"background:#f4f5f6;text-align:right;padding:7px 8px\">Days</th></tr>"
            + "".join(rows) + "</table></div>")


def apply_preview_options(html_body: str, css: str, placeholders: dict, options, db: Session,
                          employee: models.Employee) -> tuple[str, str, dict]:
    from .payslip_html_renderer import _insert_after_salary_tables

    ph = dict(placeholders)
    extra_css = []
    if not options.show_logo:
        ph["company_logo"] = _TRANSPARENT_PIXEL
        ph["company_logo_url"] = ""
        extra_css.append(".header-logo, .lh-logo, img.company-logo { display: none !important; }")
    if not options.show_paid_days:
        extra_css.append(".paid-days { display: none !important; }")
        for k in ("paid_days", "lop_days", "payable_days"):
            ph[k] = ""
    if not options.show_ytd:
        ph["earnings_rows_ytd"] = ph.get("earnings_rows", "")
        ph["deductions_rows_ytd"] = ph.get("deductions_rows", "")
        for k in [k for k in ph if k.endswith("_ytd") and k not in ("earnings_rows_ytd", "deductions_rows_ytd")]:
            ph[k] = ""
        extra_css.append(".component-table th:nth-child(3), .component-table td:nth-child(3) "
                         "{ display: none !important; }")
    if options.show_employer_contributions:
        if ph.get("employer_contributions_section") and "employer_contributions" not in html_body:
            html_body = _insert_after_salary_tables(html_body, "{{employer_contributions_section}}")
    else:
        ph["employer_contributions_section"] = ""
        ph["employer_contributions_rows"] = ""
    if options.show_leave_balance:
        ph["leave_balance_section"] = _leave_balance_section(db, employee)
        if ph["leave_balance_section"] and "{{leave_balance_section}}" not in html_body:
            html_body = _insert_after_salary_tables(html_body, "{{leave_balance_section}}")
    css = (css or "") + ("\n" + "\n".join(extra_css) if extra_css else "")
    return html_body, css, ph
