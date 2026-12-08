"""Overtime Settings and the Overtime Report (app/overtime.py).

    GET /api/overtime-settings     the company's rules (+ leave types to pick)
    PUT /api/overtime-settings     save -- Owner, or Edit/Admin on System
                                   Settings / RBAC or Payroll (Process)
    GET /api/reports/overtime      requests with session actuals and
                                   compensation; scoped to the employees the
                                   caller may see overtime requests for
"""

from __future__ import annotations

import calendar
import datetime
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from .. import crud, models, overtime, schemas
from ..database import get_db
from ..deps import get_current_user, has_column_access, plain_param, require_report

router = APIRouter(prefix="/api", tags=["overtime"])

# Overtime report: rows on screen vs. rows in the CSV / PDF export (the
# screen used to stop at 2000 rows AND count its totals from only those).
REPORT_SCREEN_ROW_LIMIT = 5000
REPORT_EXPORT_ROW_LIMIT = 50000

_EDIT_COLUMNS = ("system_settings_rbac", "payroll_process")


def _can_edit(db: Session, user: models.User) -> bool:
    return has_column_access(db, user, *_EDIT_COLUMNS)


def _settings_out(db: Session, user: models.User) -> schemas.OvertimeSettingsOut:
    s = overtime.get_settings(db, user.company_id)
    leave_type = overtime.comp_off_leave_type(db, user.company_id, s)
    types = db.scalars(select(models.LeaveType).where(models.LeaveType.company_id == user.company_id)
                       .order_by(models.LeaveType.name)).all()
    can_edit = _can_edit(db, user)
    pending = db.execute(select(func.count(), func.coalesce(func.sum(models.OvertimeCompensation.amount), 0)).where(
        models.OvertimeCompensation.company_id == user.company_id,
        models.OvertimeCompensation.status == "pending_payroll")).one() if can_edit else (0, 0)
    return schemas.OvertimeSettingsOut(
        pending_payroll_count=int(pending[0]), pending_payroll_amount=float(pending[1]),
        enabled=bool(s.enabled), compensation_mode=s.compensation_mode, rate_basis=s.rate_basis,
        rate_multiplier=float(s.rate_multiplier), monthly_days_divisor=int(s.monthly_days_divisor),
        hours_per_day=float(s.hours_per_day),
        fixed_hourly_rate=float(s.fixed_hourly_rate) if s.fixed_hourly_rate is not None else None,
        comp_off_leave_type_id=leave_type.id if leave_type else None,
        comp_off_leave_type_name=leave_type.name if leave_type else None,
        comp_off_full_day_hours=float(s.comp_off_full_day_hours),
        comp_off_half_day_hours=float(s.comp_off_half_day_hours),
        min_minutes=int(s.min_minutes), rounding=s.rounding, updated_at=s.updated_at,
        saved=db.get(models.OvertimeSettings, user.company_id) is not None,
        can_edit=can_edit,
        leave_types=[{"id": str(t.id), "name": t.name, "code": t.code} for t in types],
    )


@router.get("/overtime-settings", response_model=schemas.OvertimeSettingsOut)
def get_overtime_settings(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    return _settings_out(db, current_user)


@router.put("/overtime-settings", response_model=schemas.OvertimeSettingsOut)
def save_overtime_settings(
    payload: schemas.OvertimeSettingsUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    if not _can_edit(db, current_user):
        raise HTTPException(status_code=403, detail="Only HR / payroll administrators can change Overtime Settings.")
    if payload.comp_off_leave_type_id is not None:
        leave_type = db.get(models.LeaveType, payload.comp_off_leave_type_id)
        if leave_type is None or leave_type.company_id != current_user.company_id:
            raise HTTPException(status_code=422, detail="Choose one of your organization's leave types.")
    if payload.compensation_mode == "comp_off" and payload.comp_off_leave_type_id is None \
            and overtime.default_comp_off_leave_type(db, current_user.company_id) is None:
        raise HTTPException(status_code=422, detail="Choose the leave type to credit compensatory leave to.")
    row = db.get(models.OvertimeSettings, current_user.company_id)
    if row is None:
        row = models.OvertimeSettings(company_id=current_user.company_id)
        db.add(row)
    for key, value in payload.model_dump().items():
        setattr(row, key, value)
    row.updated_by = current_user.employee_id
    row.updated_at = datetime.datetime.now(datetime.timezone.utc)
    crud.create_audit_log(db, current_user.company_id, current_user.id, "update", "overtime_settings",
                          current_user.company_id, changes={"mode": payload.compensation_mode,
                                                            "enabled": str(payload.enabled)})
    db.commit()
    return _settings_out(db, current_user)


@router.get("/reports/overtime", response_model=schemas.OvertimeReportOut)
def overtime_report(
    from_date: datetime.date | None = Query(default=None),
    to_date: datetime.date | None = Query(default=None),
    employee_id: list[uuid.UUID] | None = Query(default=None),
    status: str | None = Query(default=None, pattern="^(pending|approved|rejected|sent_back)$"),
    session_status: str | None = Query(
        default=None, pattern="^(scheduled|clocked_in|missed_clock_in|missed_clock_out|completed)$"),
    manager_id: list[uuid.UUID] | None = Query(default=None),
    # Rows returned for the screen (newest first); totals always cover every
    # match. The CSV / PDF export asks for up to REPORT_EXPORT_ROW_LIMIT.
    row_limit: int = Query(default=REPORT_SCREEN_ROW_LIMIT, ge=1, le=REPORT_EXPORT_ROW_LIMIT),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    access: crud.ReportAccess = Depends(require_report("overtime")),
):
    row_limit = plain_param(row_limit, REPORT_SCREEN_ROW_LIMIT)
    company_id = current_user.company_id
    if overtime.advance_sessions(db, company_id):
        db.commit()
    visible = crud.get_visible_employee_ids_for_requests(db, current_user, "overtime_request")
    # Reports access (crud.report_access): never more than the caller's
    # report scope either.
    visible = crud.within_report_scope(visible, access)
    q = (select(models.OvertimeRequest, models.Employee)
         .join(models.Employee, models.Employee.id == models.OvertimeRequest.employee_id)
         .where(models.Employee.company_id == company_id)
         .order_by(models.OvertimeRequest.work_date.desc(), models.OvertimeRequest.created_at.desc()))
    if visible is not None:
        q = q.where(models.OvertimeRequest.employee_id.in_(visible or [uuid.UUID(int=0)]))
    if from_date:
        q = q.where(models.OvertimeRequest.work_date >= from_date)
    if to_date:
        q = q.where(models.OvertimeRequest.work_date <= to_date)
    if employee_id:
        q = q.where(models.OvertimeRequest.employee_id.in_(employee_id))
    if status:
        q = q.where(models.OvertimeRequest.status == status)
    if session_status:
        wanted = (session_status, "in_progress") if session_status == "clocked_in" else (session_status,)
        q = q.where(models.OvertimeRequest.session_status.in_(wanted))
    if manager_id:
        q = q.where(or_(models.Employee.reporting_manager_id.in_(manager_id),
                        models.Employee.dotted_line_manager_id.in_(manager_id)))
    # Totals over EVERY matching request in one aggregate query -- they used
    # to be summed from the capped row list. Same rules as the old per-row
    # sums: compensation is UNIQUE per request (outer join can't double
    # count); "completed" is the stored session status session_state() keeps.
    OR, OC = models.OvertimeRequest, models.OvertimeCompensation
    approved = OR.status == "approved"
    agg = db.execute(
        q.outerjoin(OC, OC.overtime_request_id == OR.id).with_only_columns(
            func.count(),
            func.count().filter(approved),
            func.coalesce(func.sum(OR.hours), 0),
            func.coalesce(func.sum(OR.hours).filter(approved), 0),
            func.count(OR.missed_in_notified_at),
            func.count(OR.missed_out_notified_at),
            func.coalesce(func.sum(OR.actual_minutes).filter(OR.session_status == "completed"), 0),
            func.coalesce(func.sum(OC.amount).filter(OC.status.is_distinct_from("skipped")), 0),
            func.coalesce(func.sum(OC.leave_days).filter(OC.status == "credited"), 0),
        ).order_by(None)
    ).one()
    rows = db.execute(
        q.options(selectinload(models.Employee.department)).order_by(OR.id).limit(row_limit + 1)
    ).all()
    truncated = len(rows) > row_limit
    rows = rows[:row_limit]
    comps = {c.overtime_request_id: c for c in db.scalars(select(models.OvertimeCompensation).where(
        models.OvertimeCompensation.overtime_request_id.in_([r.id for r, _e in rows])))} if rows else {}
    # Everything per row is looked up in bulk (this report used to run ~10
    # queries a row: day_context, end_time_of, payroll run, department).
    day_types = overtime.day_types_bulk(db, company_id, {(e.branch_id, r.work_date) for r, e in rows})
    run_ids = {c.applied_payroll_run_id for c in comps.values() if c.applied_payroll_run_id}
    runs = {run.id: run for run in db.scalars(
        select(models.PayrollRun).where(models.PayrollRun.id.in_(run_ids)))} if run_ids else {}
    names = crud.employee_display_names_bulk(
        db, {r.approver_id for r, _e in rows if r.approver_id} | {e.reporting_manager_id for _r, e in rows if e.reporting_manager_id})
    tz = crud.company_tzinfo(db, company_id)

    def missed(r):
        parts = []
        if r.missed_in_notified_at:
            parts.append(f"Missed Clock In (reminded {r.missed_in_notified_at.astimezone(tz).strftime('%d %b %I:%M %p')})")
        if r.missed_out_notified_at:
            parts.append(f"Missed Clock Out (reminded {r.missed_out_notified_at.astimezone(tz).strftime('%d %b %I:%M %p')})")
        return "; ".join(parts) or None
    out = []
    for r, e in rows:
        c = comps.get(r.id)
        period = None
        if c is not None and c.applied_payroll_run_id:
            run = runs.get(c.applied_payroll_run_id)
            if run is not None:
                period = f"{calendar.month_name[run.period_month]} {run.period_year}"
        out.append(schemas.OvertimeReportRowOut(
            request_id=r.id, employee_id=e.id, employee_name=f"{e.first_name} {e.last_name or ''}".strip(),
            employee_code=e.employee_code, department=e.department.name if e.department else None,
            work_date=r.work_date, requested_hours=float(r.hours),
            approved_hours=float(r.hours) if r.status == "approved" else None, status=r.status,
            approver_name=names.get(r.approver_id, "—") if r.approver_id else "—",
            reporting_manager_name=names.get(e.reporting_manager_id) if e.reporting_manager_id else None,
            decided_at=r.decided_at, decision_notes=r.decision_notes, reason=r.reason,
            day_type=day_types[(e.branch_id, r.work_date)],
            start_time=r.start_time, end_time=overtime.end_time_of(db, r, tz),
            missed_clock_in_at=r.missed_in_notified_at, missed_clock_out_at=r.missed_out_notified_at,
            missed_punches=missed(r),
            planned_start=r.planned_start, planned_end=r.planned_end, session_status=overtime.session_state(r),
            actual_start=r.actual_start, actual_end=r.actual_end, actual_minutes=r.actual_minutes,
            actual_duration=overtime.fmt_minutes(r.actual_minutes) if r.actual_minutes is not None else None,
            compensation_mode=c.mode if c else None, compensation_status=c.status if c else None,
            amount=float(c.amount) if c and c.amount is not None else None,
            leave_days=float(c.leave_days) if c and c.leave_days is not None else None,
            payroll_period=period,
        ))
    (n_total, n_approved, req_hours, appr_hours, missed_in, missed_out, worked, amount, leave_days) = agg
    worked = int(worked)
    return schemas.OvertimeReportOut(
        rows=out, total_requests=int(n_total), approved_requests=int(n_approved),
        total_requested_hours=round(float(req_hours), 2),
        total_approved_hours=round(float(appr_hours), 2),
        missed_clock_ins=int(missed_in),
        missed_clock_outs=int(missed_out),
        total_worked_minutes=worked, total_worked=overtime.fmt_minutes(worked),
        total_amount=round(float(amount), 2),
        total_leave_days=float(leave_days),
        truncated=truncated, row_limit=row_limit,
    )
