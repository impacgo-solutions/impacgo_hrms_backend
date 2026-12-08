"""Freelancer deactivation / offboarding -- nothing is ever deleted.

Deactivating a Freelancer (their assigned work is done, or they have left):
  * the employee row is kept, with is_active = false and status 'Inactive' -- the flag every directory,
    dropdown, assignment, attendance and payroll query already filters on, so they drop out of the regular
    UI and lists;
  * their login is refused and every open session ends (access_lifecycle.sync_login_access);
  * every historical record stays exactly where it was (work entries, timesheets, agreements and their
    acceptances, approvals, payslips, audit history) and administrators can still open the profile;
  * one append-only row in hcm_employee_offboarding_log records who / when / why / what was still open.
Re-activating reverses the flag and the login; the earlier history stays.
"""

from __future__ import annotations

import datetime
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from . import access_lifecycle, crud, models

REASONS: dict[str, str] = {
    "work_completed": "Assigned work completed",
    "left_company": "Left the company",
    "contract_ended": "Engagement ended",
    "other": "Other",
}
INACTIVE_STATUS = "Inactive"
ACTIVE_STATUS = "Active"


class OffboardingError(ValueError):
    def __init__(self, message: str, status_code: int = 409):
        super().__init__(message)
        self.status_code = status_code


def _require_freelancer(employee: models.Employee | None, company_id: uuid.UUID) -> models.Employee:
    if employee is None or employee.company_id != company_id:
        raise OffboardingError("Employee not found", 404)
    if not crud.is_freelancer(employee):
        raise OffboardingError("This is for Freelancers. Other employees leave through Offboarding > Exit requests.")
    return employee


def open_items(db: Session, employee: models.Employee) -> dict:
    """What a Freelancer still has in flight -- shown before deactivating (it is kept either way)."""
    today = crud.company_today(db, employee.company_id)
    eid = employee.id
    return {
        "active_project_allocations": db.scalar(select(func.count()).select_from(models.ProjectAllocation).where(
            models.ProjectAllocation.employee_id == eid, models.ProjectAllocation.is_active.is_(True),
            or_(models.ProjectAllocation.end_date.is_(None), models.ProjectAllocation.end_date >= today))) or 0,
        "timesheets_awaiting_approval": db.scalar(select(func.count()).select_from(models.Timesheet).where(
            models.Timesheet.employee_id == eid, models.Timesheet.status == "submitted")) or 0,
        "leave_requests_pending": db.scalar(select(func.count()).select_from(models.LeaveRequest).where(
            models.LeaveRequest.employee_id == eid, models.LeaveRequest.status == "pending")) or 0,
        "expense_claims_awaiting_approval": db.scalar(select(func.count()).select_from(models.ExpenseClaim).where(
            models.ExpenseClaim.employee_id == eid, models.ExpenseClaim.status.in_(("submitted", "pending")))) or 0,
    }


def deactivate(db: Session, employee: models.Employee, actor: models.User, reason: str, note: str | None,
               effective_date: datetime.date | None) -> models.EmployeeOffboardingEvent:
    """Flushes; the caller commits."""
    employee = _require_freelancer(employee, actor.company_id)
    if reason not in REASONS:
        raise OffboardingError("Choose a reason.", 422)
    note = (note or "").strip() or None
    if reason == "other" and not note:
        raise OffboardingError("Add a short note for the reason \"Other\".", 422)
    if not employee.is_active:
        raise OffboardingError("This Freelancer is already inactive.")
    if actor.employee_id is not None and actor.employee_id == employee.id:
        raise OffboardingError("You can't deactivate your own account.")
    today = crud.company_today(db, employee.company_id)
    if effective_date is not None and effective_date > today:
        raise OffboardingError("The end date can't be in the future -- deactivate on the day the work ends.", 422)
    items = open_items(db, employee)
    before = employee.status
    employee.is_active = False
    employee.status = INACTIVE_STATUS
    employee.updated_by = actor.id
    db.flush()
    change = access_lifecycle.sync_login_access(db, employee)  # login refused, sessions ended
    event = models.EmployeeOffboardingEvent(
        id=uuid.uuid4(), company_id=employee.company_id, employee_id=employee.id, action="deactivate",
        reason=reason, note=note, effective_date=effective_date or today, status_before=before,
        status_after=employee.status, open_items=items, performed_by=actor.id)
    db.add(event)
    crud.create_audit_log(db, employee.company_id, actor.id, "deactivate", "freelancer", employee.id,
                          changes={"reason": reason, "note": note, "status_before": before,
                                   "effective_date": str(effective_date or today), "open_items": str(items)})
    if change is not None:
        crud.create_audit_log(db, employee.company_id, actor.id, "access_revoked", "employee", employee.id,
                              changes={"status": employee.status})
    db.flush()
    return event


def reactivate(db: Session, employee: models.Employee, actor: models.User,
               note: str | None) -> models.EmployeeOffboardingEvent:
    """Flushes; the caller commits."""
    employee = _require_freelancer(employee, actor.company_id)
    if employee.is_active:
        raise OffboardingError("This Freelancer is already active.")
    note = (note or "").strip() or None
    before = employee.status
    employee.is_active = True
    employee.status = ACTIVE_STATUS
    employee.updated_by = actor.id
    db.flush()
    change = access_lifecycle.sync_login_access(db, employee)  # login back on; they sign in again
    event = models.EmployeeOffboardingEvent(
        id=uuid.uuid4(), company_id=employee.company_id, employee_id=employee.id, action="reactivate",
        note=note, effective_date=crud.company_today(db, employee.company_id), status_before=before,
        status_after=employee.status, performed_by=actor.id)
    db.add(event)
    crud.create_audit_log(db, employee.company_id, actor.id, "reactivate", "freelancer", employee.id,
                          changes={"note": note, "status_before": before})
    if change is not None:
        crud.create_audit_log(db, employee.company_id, actor.id, "access_restored", "employee", employee.id,
                              changes={"status": employee.status})
    db.flush()
    return event


def history(db: Session, employee_id: uuid.UUID) -> list[dict]:
    rows = list(db.scalars(select(models.EmployeeOffboardingEvent).where(
        models.EmployeeOffboardingEvent.employee_id == employee_id
    ).order_by(models.EmployeeOffboardingEvent.performed_at.desc())))
    names = _user_names(db, {r.performed_by for r in rows if r.performed_by})
    return [{
        "id": r.id, "action": r.action, "reason": r.reason, "reason_label": REASONS.get(r.reason or "", None),
        "note": r.note, "effective_date": r.effective_date, "performed_at": r.performed_at,
        "performed_by_name": names.get(r.performed_by), "open_items": r.open_items or {},
    } for r in rows]


def _user_names(db: Session, ids: set) -> dict:
    if not ids:
        return {}
    return {u.id: (u.full_name or u.email) for u in db.scalars(select(models.User).where(models.User.id.in_(list(ids))))}


def inactive_freelancers(db: Session, company_id: uuid.UUID, q: str | None = None) -> list[dict]:
    """Deactivated Freelancers with their latest deactivation and a summary of the work they did."""
    needle = (q or "").strip().lower()
    emps = [e for e in db.scalars(select(models.Employee).where(
        models.Employee.company_id == company_id, models.Employee.is_active.is_(False)
    ).order_by(models.Employee.first_name, models.Employee.last_name)) if crud.is_freelancer(e)]
    out = []
    ids = [e.id for e in emps]
    last_event: dict = {}
    if ids:
        for ev in db.scalars(select(models.EmployeeOffboardingEvent).where(
                models.EmployeeOffboardingEvent.employee_id.in_(ids),
                models.EmployeeOffboardingEvent.action == "deactivate"
        ).order_by(models.EmployeeOffboardingEvent.performed_at.asc())):
            last_event[ev.employee_id] = ev  # newest wins
    names = _user_names(db, {ev.performed_by for ev in last_event.values() if ev.performed_by})
    work = {}
    if ids:
        for eid, n, hours, last in db.execute(
                select(models.Timesheet.employee_id, func.count(models.WorkEntry.id),
                       func.coalesce(func.sum(models.WorkEntry.hours), 0), func.max(models.WorkEntry.entry_date))
                .join(models.Timesheet, models.Timesheet.id == models.WorkEntry.timesheet_id)
                .where(models.Timesheet.employee_id.in_(ids)).group_by(models.Timesheet.employee_id)):
            work[eid] = (int(n), float(hours), last)
    for e in emps:
        name = " ".join(p for p in (e.first_name, e.last_name) if p)
        if needle and needle not in name.lower() and needle not in (e.employee_code or "").lower():
            continue
        ev = last_event.get(e.id)
        n, hours, last = work.get(e.id, (0, 0.0, None))
        out.append({
            "employee_id": e.id, "employee_name": name, "employee_code": e.employee_code, "work_email": e.work_email,
            "date_of_joining": e.date_of_joining, "status": e.status,
            "deactivated_at": ev.performed_at if ev else None, "end_date": ev.effective_date if ev else None,
            "reason": ev.reason if ev else None, "reason_label": REASONS.get(ev.reason or "") if ev else None,
            "note": ev.note if ev else None, "deactivated_by_name": names.get(ev.performed_by) if ev else None,
            "work_entries": n, "work_hours": round(hours, 2), "last_work_date": last,
        })
    return out
