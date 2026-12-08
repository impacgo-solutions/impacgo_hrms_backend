import dataclasses
import datetime
import re
import uuid
from typing import Any, Callable, Iterator

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from .. import crud, form_config, models, report_export, report_helpers as rh, report_pdf_renderer, schemas
from ..database import get_db
from ..deps import (
    get_current_user,
    get_payroll_scope,
    require_module_enabled,
    require_report,
)

router = APIRouter(
    prefix="/api/reports", tags=["reports"],
    # L-23: every report here takes from_date/to_date -- an inverted range is
    # a 422, not an empty 200.
    dependencies=[Depends(require_module_enabled("reports")), Depends(rh.reject_inverted_range)],
)


def _employee_dimension_filters(
    stmt,
    employee_id: list[uuid.UUID] | None,
    department_id: uuid.UUID | None,
    designation_id: uuid.UUID | None,
    manager_id: list[uuid.UUID] | None,
    branch_id: uuid.UUID | None,
):
    """Applies the common People-dimension filters (Employee/Department/
    Designation/Manager/Branch) to any statement already selecting FROM
    models.Employee -- shared across every report below so "Employee,
    Department, Branch, Designation, Manager" behave identically wherever
    they're offered. Employee and Manager are multi-select (any of the
    given ids); a single id still arrives as a one-item list."""
    if employee_id:
        stmt = stmt.where(models.Employee.id.in_(employee_id))
    if department_id is not None:
        stmt = stmt.where(models.Employee.department_id == department_id)
    if designation_id is not None:
        stmt = stmt.where(models.Employee.designation_id == designation_id)
    if manager_id:
        stmt = stmt.where(models.Employee.reporting_manager_id.in_(manager_id))
    if branch_id is not None:
        stmt = stmt.where(models.Employee.branch_id == branch_id)
    return stmt


@dataclasses.dataclass
class ReportSource:
    """A report's detail table as ONE query + ONE row formatter, shared by
    the screen / PDF / synchronous CSV (every row at once: fetch + rows) and
    the background export (iter_batches: the same statement streamed from a
    server-side cursor, EXPORT_BATCH_ROWS at a time -- Performance &
    Scalability Guide s7), so the two outputs can't drift.

    [prepare] does the per-row lookups for a set of raw rows (break minutes,
    reimbursements, hourly rates...) in bulk; it is called once for the
    whole set on the screen and once per batch when streaming. Every
    report's ORDER BY ends in a unique key, so the row order is the same
    however the rows are read."""

    columns: list[str]
    stmt: Any
    format_row: Callable[[Any, Any], list[str]]
    prepare: Callable[[list], Any] = lambda raw: None
    scalars: bool = False  # stmt selects one ORM entity (projects / openings)

    def _result(self, db: Session, stmt):
        result = db.execute(stmt)
        return result.scalars() if self.scalars else result

    def fetch(self, db: Session) -> tuple[list, Any]:
        """(raw rows, prepared lookups) for the whole report."""
        raw = list(self._result(db, self.stmt).all())
        return raw, (self.prepare(raw) if raw else None)

    def rows(self, raw: list, ctx: Any) -> list[list[str]]:
        return [self.format_row(r, ctx) for r in raw]

    def iter_batches(self, db: Session, batch_rows: int) -> Iterator[list[list[str]]]:
        """Formatted rows, at most [batch_rows] held at a time."""
        stmt = self.stmt.execution_options(stream_results=True, yield_per=batch_rows)
        for part in self._result(db, stmt).partitions(batch_rows):
            part = list(part)
            ctx = self.prepare(part)
            yield [self.format_row(r, ctx) for r in part]
            del part, ctx


_MONTH_NAMES = [
    "", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
]


def _fmt_inr(value: float | None) -> str:
    """Format a numeric value as Indian rupees with commas, or '—' for zero/None."""
    if value is None or value == 0:
        return "—"
    # Indian comma grouping: last 3 digits, then groups of 2
    s = str(int(round(value)))
    if len(s) <= 3:
        return f"₹{s}"
    last3 = s[-3:]
    rest = s[:-3]
    parts = []
    while len(rest) > 2:
        parts.append(rest[-2:])
        rest = rest[:-2]
    if rest:
        parts.append(rest)
    formatted = ",".join(reversed(parts)) + "," + last3
    return f"₹{formatted}"


def _fmt_num(value: float | None) -> str:
    if value is None:
        return "0"
    if value == int(value):
        return str(int(value))
    return f"{value:.1f}"


def _attendance_totals(
    db: Session,
    company_id: uuid.UUID,
    from_date: datetime.date,
    to_date: datetime.date,
    visible_ids: list[uuid.UUID] | None,
    employee_id: list[uuid.UUID] | None,
    department_id: uuid.UUID | None,
    designation_id: uuid.UUID | None,
    manager_id: list[uuid.UUID] | None,
    branch_id: uuid.UUID | None,
):
    """Runs the attendance aggregate for [from_date, to_date] under the
    given filters and returns (rows_raw, totals) -- rows_raw is the
    per-employee breakdown (used for the detail table + dept-wise bar
    chart), totals is the company/team-wide numeric summary (used for the
    headline stat cards, the status donut, and -- called a second time for
    the previous period -- period-over-period comparison)."""
    rows_raw = db.execute(_attendance_stmt(
        company_id, from_date, to_date, visible_ids,
        employee_id, department_id, designation_id, manager_id, branch_id,
    )).all()
    return rows_raw, _attendance_sum(rows_raw)


def _attendance_sum(rows_raw) -> dict:
    return {
        "present": sum(int(r.present_count) for r in rows_raw),
        "absent": sum(int(r.absent_count) for r in rows_raw),
        "late": sum(int(r.late_count) for r in rows_raw),
        "on_leave": sum(int(r.leave_count) for r in rows_raw),
        "wfh": sum(int(r.wfh_count) for r in rows_raw),
        "hours": sum(float(r.hours_sum) for r in rows_raw),
        "worked_days": sum(int(r.worked_days) for r in rows_raw),
        "employees": len(rows_raw),
    }


def _attendance_stmt(
    company_id: uuid.UUID,
    from_date: datetime.date,
    to_date: datetime.date,
    visible_ids: list[uuid.UUID] | None,
    employee_id: list[uuid.UUID] | None,
    department_id: uuid.UUID | None,
    designation_id: uuid.UUID | None,
    manager_id: list[uuid.UUID] | None,
    branch_id: uuid.UUID | None,
):
    """The per-employee attendance aggregate (one row per employee)."""
    # Attended days other than "late" (late has its own column/slice); the
    # same attended-status set the dashboard uses (crud._PRESENT_STATUSES).
    present_count = func.coalesce(
        func.sum(case((models.AttendanceRecord.status.in_(
            [s for s in crud._PRESENT_STATUSES if s != "late"]
        ), 1), else_=0)), 0
    ).label("present_count")
    absent_count = func.coalesce(
        func.sum(case((models.AttendanceRecord.status == "absent", 1), else_=0)), 0
    ).label("absent_count")
    late_count = func.coalesce(
        func.sum(case((models.AttendanceRecord.status == "late", 1), else_=0)), 0
    ).label("late_count")
    # Approved-leave days (status "on_leave": Frappe-imported history and the
    # auto-absent job's leave days) -- used to be counted nowhere.
    leave_count = func.coalesce(
        func.sum(case((models.AttendanceRecord.status == "on_leave", 1), else_=0)), 0
    ).label("leave_count")
    # The employee's own manually-selected Work Mode for the day (see
    # AttendanceRecord.work_mode) -- attendance `status` never actually
    # takes the value "wfh" (see crud.clock_in_out), so this used to always
    # report zero regardless of real WFH days.
    wfh_count = func.coalesce(
        func.sum(case((models.AttendanceRecord.work_mode == "WFH", 1), else_=0)), 0
    ).label("wfh_count")
    hours_sum = func.coalesce(func.sum(models.AttendanceRecord.work_hours), 0).label("hours_sum")
    # Days with worked time (at least one completed Clock In -> Clock Out):
    # the divisor of "Avg Hours / Day".
    worked_days = func.coalesce(
        func.sum(case((models.AttendanceRecord.work_hours > 0, 1), else_=0)), 0
    ).label("worked_days")

    stmt = (
        select(
            models.Employee.id,
            models.Employee.first_name,
            models.Employee.last_name,
            models.Branch.name.label("branch_name"),
            models.Department.name.label("dept_name"),
            present_count,
            absent_count,
            late_count,
            leave_count,
            wfh_count,
            hours_sum,
            worked_days,
        )
        .outerjoin(
            models.AttendanceRecord,
            (models.AttendanceRecord.employee_id == models.Employee.id)
            & (models.AttendanceRecord.attendance_date >= from_date)
            & (models.AttendanceRecord.attendance_date <= to_date),
        )
        .outerjoin(models.Branch, models.Branch.id == models.Employee.branch_id)
        .outerjoin(models.Department, models.Department.id == models.Employee.department_id)
        .where(models.Employee.company_id == company_id)
        .group_by(
            models.Employee.id,
            models.Employee.first_name,
            models.Employee.last_name,
            models.Branch.name,
            models.Department.name,
        )
        .order_by(models.Employee.first_name, models.Employee.id)
    )
    stmt = _employee_dimension_filters(
        stmt, employee_id, department_id, designation_id, manager_id, branch_id
    )
    if visible_ids is not None:
        stmt = stmt.where(models.Employee.id.in_(visible_ids))
    return stmt


def _attendance_break_minutes(
    db: Session, employee_ids: list, from_date: datetime.date, to_date: datetime.date,
) -> dict[uuid.UUID, float]:
    """Break Management -- total completed-break minutes per employee over
    the range, one lightweight GROUP BY query (an in-progress break with
    no break_end yet is excluded, same "reports are about settled
    history" convention as everything else here). Merged into the
    per-employee rows rather than joined directly into the main
    aggregate query, which would otherwise multiply AttendanceRecord rows
    per break and corrupt every other sum in that query."""
    if not employee_ids:
        return {}
    break_stmt = (
        select(
            models.AttendanceRecord.employee_id,
            func.coalesce(
                func.sum(
                    func.extract(
                        "epoch", models.BreakRecord.break_end - models.BreakRecord.break_start
                    ) / 60
                ), 0,
            ).label("break_minutes"),
        )
        .join(models.AttendanceRecord, models.AttendanceRecord.id == models.BreakRecord.attendance_record_id)
        .where(
            models.AttendanceRecord.employee_id.in_(employee_ids),
            models.AttendanceRecord.attendance_date >= from_date,
            models.AttendanceRecord.attendance_date <= to_date,
            models.BreakRecord.break_end.is_not(None),
        )
        .group_by(models.AttendanceRecord.employee_id)
    )
    return {row.employee_id: float(row.break_minutes) for row in db.execute(break_stmt).all()}


def _attendance_net(r, breaks: dict) -> tuple[float, float]:
    """(break minutes, net hours) of one aggregate row."""
    break_min = breaks.get(r.id, 0.0)
    return break_min, float(r.hours_sum) - break_min / 60


_ATTENDANCE_COLUMNS = [
    "Employee", "Branch", "Department", "Present", "Absent", "Late", "On Leave", "WFH",
    "Hours Logged", "Break (min)", "Net Hours", "Avg Hours / Day",
]


def _attendance_source(
    db: Session, current_user: models.User, access: crud.ReportAccess,
    from_date: datetime.date, to_date: datetime.date,
    branch_id: uuid.UUID | None = None, department_id: uuid.UUID | None = None,
    designation_id: uuid.UUID | None = None, manager_id: list[uuid.UUID] | None = None,
    employee_id: list[uuid.UUID] | None = None,
) -> ReportSource:
    def fmt(r, breaks) -> list[str]:
        break_min, net_hours = _attendance_net(r, breaks)
        return [
            f"{r.first_name} {r.last_name or ''}".strip(),
            r.branch_name or "—",
            r.dept_name or "—",
            str(int(r.present_count)),
            str(int(r.absent_count)),
            str(int(r.late_count)),
            str(int(r.leave_count)),
            str(int(r.wfh_count)),
            f"{float(r.hours_sum):.1f}",
            f"{break_min:.0f}",
            f"{net_hours:.1f}",
            # Net hours averaged over the days actually worked.
            f"{net_hours / int(r.worked_days):.1f}" if int(r.worked_days) else "—",
        ]

    return ReportSource(
        columns=list(_ATTENDANCE_COLUMNS),
        stmt=_attendance_stmt(
            current_user.company_id, from_date, to_date, access.employee_ids,
            employee_id, department_id, designation_id, manager_id, branch_id,
        ),
        format_row=fmt,
        prepare=lambda raw: _attendance_break_minutes(db, [r.id for r in raw], from_date, to_date),
    )


@router.get("/attendance", response_model=schemas.ReportOut)
def attendance_report(
    from_date: datetime.date,
    to_date: datetime.date,
    branch_id: uuid.UUID | None = None,
    department_id: uuid.UUID | None = None,
    designation_id: uuid.UUID | None = None,
    manager_id: list[uuid.UUID] | None = Query(default=None),
    employee_id: list[uuid.UUID] | None = Query(default=None),
    compare_previous: bool = False,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    access: crud.ReportAccess = Depends(require_report("attendance")),
) -> schemas.ReportOut:
    company_id = current_user.company_id
    # crud.report_access: whose data this caller may see (None = everyone).
    visible_ids = access.employee_ids

    src = _attendance_source(
        db, current_user, access, from_date, to_date, branch_id=branch_id, department_id=department_id,
        designation_id=designation_id, manager_id=manager_id, employee_id=employee_id,
    )
    rows_raw, breaks = src.fetch(db)
    totals = _attendance_sum(rows_raw)
    matched_ids_early = [r.id for r in rows_raw]

    columns = src.columns
    rows = src.rows(rows_raw, breaks)
    dept_present: dict[str, float] = {}
    total_break_minutes_all = 0.0
    total_net_hours = 0.0

    for r in rows_raw:
        dept_name = r.dept_name or "—"
        dept_present[dept_name] = dept_present.get(dept_name, 0.0) + int(r.present_count)
        break_min, net_hours = _attendance_net(r, breaks)
        total_break_minutes_all += break_min
        total_net_hours += net_hours

    total_employees = totals["employees"]
    avg_present = (
        round((totals["present"] + totals["late"]) / total_employees, 1) if total_employees > 0 else 0.0
    )

    summary = {
        "Total Employees": str(total_employees),
        "Avg Present Days": f"{avg_present:.1f}",
        "Leave Days": str(totals["on_leave"]),
        "Total Hours": f"{totals['hours']:.1f}",
        "Total Break Hours": f"{total_break_minutes_all / 60:.1f}",
        "Net Working Hours": f"{total_net_hours:.1f}",
        "Avg Hours / Day": (f"{total_net_hours / totals['worked_days']:.1f}"
                            if totals["worked_days"] else "0.0"),
    }

    # Daily present-count trend -- one lightweight query grouped by the raw
    # date, then bucketed daily/weekly/monthly by report_helpers depending
    # on how wide [from_date, to_date] actually is.
    matched_ids = matched_ids_early
    daily_present: dict[datetime.date, float] = {}
    if matched_ids:
        trend_stmt = (
            select(
                models.AttendanceRecord.attendance_date,
                func.count().label("cnt"),
            )
            .where(
                models.AttendanceRecord.employee_id.in_(matched_ids),
                models.AttendanceRecord.attendance_date >= from_date,
                models.AttendanceRecord.attendance_date <= to_date,
                models.AttendanceRecord.status.in_(crud._PRESENT_STATUSES),
            )
            .group_by(models.AttendanceRecord.attendance_date)
        )
        daily_present = {row.attendance_date: float(row.cnt) for row in db.execute(trend_stmt).all()}

    charts = [
        rh.donut_chart(
            "Attendance Status Breakdown", "Days",
            [
                ("Present", totals["present"]),
                ("Absent", totals["absent"]),
                ("Late", totals["late"]),
                ("On Leave", totals["on_leave"]),
                ("WFH", totals["wfh"]),
            ],
        ),
        rh.bar_chart(
            "Present Days by Department", "Present Days",
            sorted(dept_present.items(), key=lambda kv: kv[0]),
        ),
        rh.line_chart(
            "Present-Day Trend", "Present",
            rh.bucket_daily_values(daily_present, from_date, to_date),
        ),
    ]

    comparison = None
    if compare_previous:
        prev_from, prev_to = rh.previous_period(from_date, to_date)
        _prev_rows, prev_totals = _attendance_totals(
            db, company_id, prev_from, prev_to, visible_ids,
            employee_id, department_id, designation_id, manager_id, branch_id,
        )
        prev_avg_present = (
            round((prev_totals["present"] + prev_totals["late"]) / prev_totals["employees"], 1)
            if prev_totals["employees"] > 0 else 0.0
        )
        comparison = rh.build_comparison(
            {
                "Total Employees": float(total_employees),
                "Avg Present Days": avg_present,
                "Total Hours": totals["hours"],
            },
            {
                "Total Employees": float(prev_totals["employees"]),
                "Avg Present Days": prev_avg_present,
                "Total Hours": prev_totals["hours"],
            },
        )

    return schemas.ReportOut(
        report_type="attendance",
        from_date=str(from_date),
        to_date=str(to_date),
        columns=columns,
        rows=rows,
        summary=summary,
        charts=charts,
        comparison=comparison,
    )


def _hourly_rates(db: Session, employee_ids) -> dict:
    """employee id -> current hourly rate, for rate-paid workers (contract /
    Freelancer) on an hourly rate -- the "Est. Cost" report column. Daily
    rates aren't priced per hour, so they're left out ("—")."""
    ids = [i for i in set(employee_ids) if i is not None]
    if not ids:
        return {}
    out = {}
    for e in db.scalars(select(models.Employee).where(models.Employee.id.in_(ids))):
        if crud.is_rate_paid_employee(e) and e.contract_rate_unit == "hourly" and e.contract_rate_amount:
            out[e.id] = float(e.contract_rate_amount)
    return out


def _est_cost(rates: dict, employee_id, hours: float) -> str:
    rate = rates.get(employee_id)
    return _fmt_inr(round(hours * rate, 2)) if rate is not None else "—"


@router.get("/timesheet", response_model=schemas.ReportOut)
def timesheet_report(
    from_date: datetime.date,
    to_date: datetime.date,
    branch_id: uuid.UUID | None = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    access: crud.ReportAccess = Depends(require_report("timesheet")),
    payroll_scope: str = Depends(get_payroll_scope),
) -> schemas.ReportOut:
    src = _timesheet_source(db, current_user, access, payroll_scope, from_date, to_date, branch_id=branch_id)
    rows_raw, _rates = src.fetch(db)
    columns = src.columns
    rows = src.rows(rows_raw, _rates)
    grand_total = sum(float(r.total_sum) for r in rows_raw)
    grand_billable = sum(float(r.billable_sum) for r in rows_raw)

    utilization_pct = round(grand_billable / grand_total * 100, 1) if grand_total > 0 else 0.0

    summary = {
        "Total Hours": f"{grand_total:.1f}",
        "Billable Hours": f"{grand_billable:.1f}",
        "Utilization %": f"{utilization_pct:.1f}%",
    }

    return schemas.ReportOut(
        report_type="timesheet",
        from_date=str(from_date),
        to_date=str(to_date),
        columns=columns,
        rows=rows,
        summary=summary,
    )


def _timesheet_source(
    db: Session, current_user: models.User, access: crud.ReportAccess, payroll_scope: str,
    from_date: datetime.date, to_date: datetime.date, branch_id: uuid.UUID | None = None,
) -> ReportSource:
    """One row per employee x project. An employee with project rows
    doesn't also get the no-project ("—") row the outer join produces; an
    employee with no hours at all keeps that one row. Done in SQL (window
    count per employee) so the rows can be streamed."""
    company_id = current_user.company_id
    # crud.report_access: whose data this caller may see (None = everyone).
    visible_ids = access.employee_ids

    billable_sum = func.coalesce(
        func.sum(case((models.WorkEntry.is_billable == True, models.WorkEntry.hours), else_=0)), 0  # noqa: E712
    ).label("billable_sum")
    non_billable_sum = func.coalesce(
        func.sum(case((models.WorkEntry.is_billable == False, models.WorkEntry.hours), else_=0)), 0  # noqa: E712
    ).label("non_billable_sum")
    total_sum = func.coalesce(func.sum(models.WorkEntry.hours), 0).label("total_sum")
    # Hours logged via Project > "Other" (not an assigned project).
    other_sum = func.coalesce(
        func.sum(case((models.WorkEntry.is_other_project == True, models.WorkEntry.hours), else_=0)), 0  # noqa: E712
    ).label("other_sum")

    stmt = (
        select(
            models.Employee.id,
            models.Employee.first_name,
            models.Employee.last_name,
            models.Branch.name.label("branch_name"),
            models.Project.name.label("project_name"),
            models.Project.code.label("project_code"),
            billable_sum,
            non_billable_sum,
            total_sum,
            other_sum,
            func.count(models.Project.name).over(partition_by=models.Employee.id).label("project_rows"),
        )
        .outerjoin(
            models.Timesheet,
            models.Timesheet.employee_id == models.Employee.id,
        )
        .outerjoin(
            models.WorkEntry,
            (models.WorkEntry.timesheet_id == models.Timesheet.id)
            & (models.WorkEntry.entry_date >= from_date)
            & (models.WorkEntry.entry_date <= to_date),
        )
        .outerjoin(models.Project, models.Project.id == models.WorkEntry.project_id)
        .outerjoin(models.Branch, models.Branch.id == models.Employee.branch_id)
        .where(models.Employee.company_id == company_id)
        .group_by(
            models.Employee.id,
            models.Employee.first_name,
            models.Employee.last_name,
            models.Branch.name,
            models.Project.name,
            models.Project.code,
        )
    )

    if branch_id is not None:
        stmt = stmt.where(models.Employee.branch_id == branch_id)
    if visible_ids is not None:
        stmt = stmt.where(models.Employee.id.in_(visible_ids))
    sub = stmt.subquery()
    stmt = (
        select(sub)
        .where(or_(sub.c.project_name.is_not(None), sub.c.project_rows == 0))
        .order_by(sub.c.first_name, sub.c.project_name, sub.c.id, sub.c.project_code)
    )

    columns = ["Employee", "Branch", "Project ID", "Project", "Billable Hrs", "Non-Billable Hrs", "Total Hrs"]
    # Pay data: only for org-wide payroll access (same gate as the payroll report).
    show_cost = payroll_scope == "org"
    if show_cost:
        columns.append("Est. Cost")

    def fmt(r, rates) -> list[str]:
        b = float(r.billable_sum)
        nb = float(r.non_billable_sum)
        t = float(r.total_sum)
        row = [
            f"{r.first_name} {r.last_name or ''}".strip(),
            r.branch_name or "—",
            (r.project_code or "—") if r.project_name else "—",
            # Hours logged under Project > "Other" are marked on the project.
            ((r.project_name + (" (Other project)" if float(r.other_sum) >= t > 0 else
                                f" (incl. {float(r.other_sum):.1f}h as Other)" if float(r.other_sum) > 0 else ""))
             if r.project_name else "—"),
            f"{b:.1f}",
            f"{nb:.1f}",
            f"{t:.1f}",
        ]
        if show_cost:
            row.append(_est_cost(rates, r.id, t))
        return row

    return ReportSource(
        columns=columns, stmt=stmt, format_row=fmt,
        prepare=lambda raw: _hourly_rates(db, [r.id for r in raw]) if show_cost else {},
    )


@router.get("/payroll", response_model=schemas.ReportOut)
def payroll_report(
    from_date: datetime.date,
    to_date: datetime.date,
    branch_id: uuid.UUID | None = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    access: crud.ReportAccess = Depends(require_report("payroll")),
    payroll_scope: str = Depends(get_payroll_scope),
) -> schemas.ReportOut:
    src = _payroll_source(db, current_user, access, payroll_scope, from_date, to_date, branch_id=branch_id)
    rows_raw, reimb_by_slip = src.fetch(db)
    columns = src.columns
    rows = src.rows(rows_raw, reimb_by_slip)
    total_gross = 0.0
    total_net = 0.0
    total_travel = 0.0
    total_expense = 0.0
    emp_ids: set[str] = set()

    for r in rows_raw:
        emp_ids.add(str(r.employee_id))
        gross, _deductions, net, travel, expense = _payroll_amounts(r, reimb_by_slip)
        total_gross += gross
        total_net += net
        total_travel += travel
        total_expense += expense

    summary = {
        "Total Gross Pay": _fmt_inr(total_gross),
        "Total Net Pay": _fmt_inr(total_net),
        "Employee Count": str(len(emp_ids)),
        "Travel Reimbursements": _fmt_inr(total_travel),
        "Expense Reimbursements": _fmt_inr(total_expense),
        "Total Payable": _fmt_inr(total_net + total_travel + total_expense),
    }

    return schemas.ReportOut(
        report_type="payroll",
        from_date=str(from_date),
        to_date=str(to_date),
        columns=columns,
        rows=rows,
        summary=summary,
    )


def _payroll_amounts(r, reimb_by_slip: dict) -> tuple[float, float, float, float, float]:
    """(gross, deductions, net, travel reimbursement, expense reimbursement)."""
    reimb = reimb_by_slip.get(r.slip_id, {})
    return (float(r.gross_pay), float(r.total_deductions), float(r.net_pay),
            reimb.get("travel_request", 0.0), reimb.get("expense_claim", 0.0))


def _payroll_reimbursements(db: Session, slip_ids: list) -> dict[uuid.UUID, dict[str, float]]:
    """Approved Travel / Expense reimbursements paid with each slip (Payroll
    > Salary Structure > Reimbursement Components), per source type --
    reported beside, never inside, gross/net salary."""
    reimb_by_slip: dict[uuid.UUID, dict[str, float]] = {}
    if not slip_ids:
        return reimb_by_slip
    for slip_id, source_type, amount in db.execute(
        select(
            models.SalarySlipReimbursementLine.slip_id,
            models.PayrollReimbursementInclusion.source_type,
            func.sum(models.SalarySlipReimbursementLine.amount),
        )
        .join(
            models.PayrollReimbursementInclusion,
            models.PayrollReimbursementInclusion.id == models.SalarySlipReimbursementLine.inclusion_id,
        )
        .where(models.SalarySlipReimbursementLine.slip_id.in_(slip_ids))
        .group_by(models.SalarySlipReimbursementLine.slip_id, models.PayrollReimbursementInclusion.source_type)
    ).all():
        reimb_by_slip.setdefault(slip_id, {})[source_type] = float(amount or 0)
    return reimb_by_slip


def _payroll_source(
    db: Session, current_user: models.User, access: crud.ReportAccess, payroll_scope: str,
    from_date: datetime.date, to_date: datetime.date, branch_id: uuid.UUID | None = None,
) -> ReportSource:
    # H-15: every column of this report is pay data (gross, deductions,
    # net, reimbursements). Same gate as the payslips themselves --
    # org-wide payroll scope (Owner / payroll_process Edit-Admin / an
    # admin-set Payroll level) -- so a Manager can't read team pay here
    # while getting 403 on the payslips.
    if payroll_scope != "org":
        raise HTTPException(
            status_code=403,
            detail="The Payroll report needs org-wide payroll access.",
        )
    company_id = current_user.company_id
    # crud.report_access: whose data this caller may see (None = everyone).
    visible_ids = access.employee_ids

    stmt = (
        select(
            models.SalarySlip.id.label("slip_id"),
            models.SalarySlip.employee_id,
            models.Employee.first_name,
            models.Employee.last_name,
            models.Department.name.label("dept_name"),
            models.PayrollRun.period_month,
            models.PayrollRun.period_year,
            models.SalarySlip.gross_pay,
            models.SalarySlip.total_deductions,
            models.SalarySlip.net_pay,
        )
        .join(models.PayrollRun, models.PayrollRun.id == models.SalarySlip.payroll_run_id)
        .join(models.Employee, models.Employee.id == models.SalarySlip.employee_id)
        .outerjoin(models.Department, models.Department.id == models.Employee.department_id)
        .where(models.PayrollRun.company_id == company_id)
        .where(models.PayrollRun.from_date <= to_date)
        .where(models.PayrollRun.to_date >= from_date)
        .order_by(
            models.PayrollRun.period_year,
            models.PayrollRun.period_month,
            models.Employee.first_name,
            models.SalarySlip.id,
        )
    )

    if branch_id is not None:
        stmt = stmt.where(models.Employee.branch_id == branch_id)
    if visible_ids is not None:
        stmt = stmt.where(models.Employee.id.in_(visible_ids))

    def fmt(r, reimb_by_slip) -> list[str]:
        month_name = _MONTH_NAMES[r.period_month] if 1 <= r.period_month <= 12 else str(r.period_month)
        gross, deductions, net, travel, expense = _payroll_amounts(r, reimb_by_slip)
        return [
            f"{r.first_name} {r.last_name or ''}".strip(),
            r.dept_name or "—",
            f"{month_name} {r.period_year}",
            _fmt_inr(gross),
            _fmt_inr(deductions),
            _fmt_inr(net),
            _fmt_inr(travel),
            _fmt_inr(expense),
            _fmt_inr(net + travel + expense),
        ]

    return ReportSource(
        columns=[
            "Employee", "Department", "Period", "Gross Pay", "Deductions", "Net Pay",
            "Travel Reimbursement", "Expense Reimbursement", "Total Payable",
        ],
        stmt=stmt, format_row=fmt,
        prepare=lambda raw: _payroll_reimbursements(db, [r.slip_id for r in raw]),
    )


@router.get("/project", response_model=schemas.ReportOut)
def project_report(
    from_date: datetime.date,
    to_date: datetime.date,
    branch_id: uuid.UUID | None = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    access: crud.ReportAccess = Depends(require_report("project")),
) -> schemas.ReportOut:
    src = _project_source(db, current_user, access, from_date, to_date, branch_id=branch_id)
    projects, lookups = src.fetch(db)

    if not projects:
        return schemas.ReportOut(
            report_type="project",
            from_date=str(from_date),
            to_date=str(to_date),
            columns=src.columns,
            rows=[],
            summary={"Total Projects": "0", "Active": "0", "Avg Progress %": "0.0"},
        )

    columns = src.columns
    rows = src.rows(projects, lookups)
    progress_by_project = lookups[2]
    total_progress = sum(progress_by_project.get(p.id, 0) for p in projects)
    active_count = sum(1 for p in projects if p.status == "active")

    avg_progress = round(total_progress / len(projects), 1) if projects else 0.0

    summary = {
        "Total Projects": str(len(projects)),
        "Active": str(active_count),
        "Avg Progress %": f"{avg_progress:.1f}",
    }

    return schemas.ReportOut(
        report_type="project",
        from_date=str(from_date),
        to_date=str(to_date),
        columns=columns,
        rows=rows,
        summary=summary,
    )


def _project_lookups(db: Session, projects: list, from_date: datetime.date, to_date: datetime.date):
    """(logged hours, budget rows, progress %) per project id, and the
    client / PM display names, for a set of projects. (Names are looked up
    here rather than with selectinload, which can't be combined with the
    streamed export's yield_per.)"""
    project_ids = [p.id for p in projects]
    customer_ids = {p.customer_id for p in projects if p.customer_id is not None}
    pm_ids = {p.project_manager_id for p in projects if p.project_manager_id is not None}
    customers = dict(db.execute(
        select(models.Customer.id, models.Customer.name).where(models.Customer.id.in_(customer_ids))
    ).all()) if customer_ids else {}
    managers = {
        e.id: crud._full_name(e)
        for e in db.scalars(select(models.Employee).where(models.Employee.id.in_(pm_ids)))
    } if pm_ids else {}
    # Aggregate logged hours per project in date range
    hours_stmt = (
        select(
            models.WorkEntry.project_id,
            func.coalesce(func.sum(models.WorkEntry.hours), 0).label("logged_hours"),
        )
        .where(models.WorkEntry.project_id.in_(project_ids))
        .where(models.WorkEntry.entry_date >= from_date)
        .where(models.WorkEntry.entry_date <= to_date)
        .group_by(models.WorkEntry.project_id)
    )
    hours_by_project: dict[uuid.UUID, float] = {
        row.project_id: float(row.logged_hours)
        for row in db.execute(hours_stmt).all()
    }
    # One grouped query each instead of a budget (+SAVEPOINT) and progress
    # query per project (PERF-02).
    return (hours_by_project, crud.get_project_budgets_bulk(db, project_ids),
            crud.get_project_progress_bulk(db, project_ids), customers, managers)


def _project_source(
    db: Session, current_user: models.User, access: crud.ReportAccess,
    from_date: datetime.date, to_date: datetime.date, branch_id: uuid.UUID | None = None,
) -> ReportSource:
    company_id = current_user.company_id
    # crud.report_access: whose data this caller may see (None = everyone).
    visible_ids = access.employee_ids

    # Projects for this company -- "team" scope limits to projects the
    # caller's visible employees either manage or are allocated to.
    proj_stmt = (
        select(models.Project)
        # Archived projects stay out of the report (crud.list_projects).
        .where(models.Project.company_id == company_id, models.Project.is_active.is_(True))
        .order_by(models.Project.name, models.Project.id)
    )
    if branch_id is not None:
        proj_stmt = proj_stmt.where(models.Project.branch_id == branch_id)
    if visible_ids is not None:
        allocated_project_ids = select(models.ProjectAllocation.project_id).where(
            models.ProjectAllocation.employee_id.in_(visible_ids)
        )
        proj_stmt = proj_stmt.where(
            models.Project.project_manager_id.in_(visible_ids)
            | models.Project.id.in_(allocated_project_ids)
        )

    def fmt(p, lookups) -> list[str]:
        hours_by_project, budgets_by_project, progress_by_project, customers, managers = lookups
        budget_row = budgets_by_project.get(p.id)
        return [
            p.code or "—",
            p.name,
            customers.get(p.customer_id, "—") if p.customer_id else "—",
            p.status,
            managers.get(p.project_manager_id, "—") if p.project_manager_id else "—",
            crud.format_budget_amount(
                float(budget_row.planned_amount) if budget_row else None,
                budget_row.currency_code if budget_row else None,
            ),
            f"{hours_by_project.get(p.id, 0.0):.1f}",
            f"{progress_by_project.get(p.id, 0)}%",
            p.planned_start_date.isoformat() if p.planned_start_date else "—",
            p.planned_end_date.isoformat() if p.planned_end_date else "—",
        ]

    return ReportSource(
        columns=["Project ID", "Project", "Client", "Status", "PM", "Budget", "Logged Hrs", "Progress %",
                 "Start", "End"],
        stmt=proj_stmt, format_row=fmt, scalars=True,
        prepare=lambda projects: _project_lookups(db, projects, from_date, to_date),
    )


@router.get("/performance", response_model=schemas.ReportOut)
def performance_report(
    from_date: datetime.date,
    to_date: datetime.date,
    branch_id: uuid.UUID | None = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    access: crud.ReportAccess = Depends(require_report("performance")),
) -> schemas.ReportOut:
    src = _performance_source(db, current_user, access, from_date, to_date, branch_id=branch_id)
    emp_rows, lookups = src.fetch(db)
    columns = src.columns
    rows = src.rows(emp_rows, lookups)
    total_okr_progress = 0.0
    okr_count = 0
    total_recognitions = 0
    for r in emp_rows:
        okr_val = lookups[0].get(f"{r.first_name} {r.last_name or ''}".strip())
        if okr_val is not None:
            total_okr_progress += okr_val
            okr_count += 1
        total_recognitions += int(r.rec_count)

    avg_okr = round(total_okr_progress / okr_count, 1) if okr_count > 0 else 0.0

    summary = {
        "Total Employees": str(len(emp_rows)),
        "Avg OKR Progress": f"{avg_okr:.1f}%",
        "Total Recognitions": str(total_recognitions),
    }

    return schemas.ReportOut(
        report_type="performance",
        from_date=str(from_date),
        to_date=str(to_date),
        columns=columns,
        rows=rows,
        summary=summary,
    )


def _performance_source(
    db: Session, current_user: models.User, access: crud.ReportAccess,
    from_date: datetime.date, to_date: datetime.date, branch_id: uuid.UUID | None = None,
) -> ReportSource:
    company_id = current_user.company_id
    # crud.report_access: whose data this caller may see (None = everyone).
    visible_ids = access.employee_ids

    # 1. Employees with recognition count in date range
    rec_stmt = (
        select(
            models.Employee.id,
            models.Employee.first_name,
            models.Employee.last_name,
            models.Department.name.label("dept_name"),
            models.Branch.name.label("branch_name"),
            func.coalesce(func.count(models.Recognition.id), 0).label("rec_count"),
        )
        .outerjoin(
            models.Recognition,
            (models.Recognition.employee_id == models.Employee.id)
            & (models.Recognition.given_on >= from_date)
            & (models.Recognition.given_on <= to_date),
        )
        .outerjoin(models.Department, models.Department.id == models.Employee.department_id)
        .outerjoin(models.Branch, models.Branch.id == models.Employee.branch_id)
        .where(models.Employee.company_id == company_id)
        .group_by(
            models.Employee.id,
            models.Employee.first_name,
            models.Employee.last_name,
            models.Department.name,
            models.Branch.name,
        )
        .order_by(models.Employee.first_name, models.Employee.id)
    )

    if branch_id is not None:
        rec_stmt = rec_stmt.where(models.Employee.branch_id == branch_id)
    if visible_ids is not None:
        rec_stmt = rec_stmt.where(models.Employee.id.in_(visible_ids))

    # 2. OKRs for the company — group by owner_name, average progress
    okr_stmt = (
        select(
            models.CompanyOkr.owner_name,
            func.avg(models.CompanyOkr.progress_pct).label("avg_progress"),
        )
        .where(models.CompanyOkr.company_id == company_id)
        .group_by(models.CompanyOkr.owner_name)
    )
    okr_by_name: dict[str, float] = {
        row.owner_name: float(row.avg_progress)
        for row in db.execute(okr_stmt).all()
    }

    # 3. Appraisal cycle review status
    cycle_stmt = (
        select(models.AppraisalCycle.status)
        .where(models.AppraisalCycle.company_id == company_id)
        .order_by(models.AppraisalCycle.from_date.desc())
        .limit(1)
    )
    latest_cycle = db.execute(cycle_stmt).scalar_one_or_none()
    review_status = "In Progress" if latest_cycle == "active" else "Completed"
    lookups = (okr_by_name, review_status)  # company-wide, the same for every batch

    def fmt(r, lookups) -> list[str]:
        okr_by_name, review_status = lookups
        full_name = f"{r.first_name} {r.last_name or ''}".strip()
        okr_val = okr_by_name.get(full_name)
        return [
            full_name,
            r.dept_name or "—",
            r.branch_name or "—",
            f"{okr_val:.1f}%" if okr_val is not None else "—",
            str(int(r.rec_count)),
            review_status,
        ]

    return ReportSource(
        columns=["Employee", "Department", "Branch", "OKR Progress", "Recognitions", "Review Status"],
        stmt=rec_stmt, format_row=fmt, prepare=lambda raw: lookups,
    )


@router.get("/utilization", response_model=schemas.ReportOut)
def utilization_report(
    from_date: datetime.date,
    to_date: datetime.date,
    branch_id: uuid.UUID | None = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    access: crud.ReportAccess = Depends(require_report("utilization")),
    payroll_scope: str = Depends(get_payroll_scope),
) -> schemas.ReportOut:
    src = _utilization_source(db, current_user, access, payroll_scope, from_date, to_date, branch_id=branch_id)
    rows_raw, rates = src.fetch(db)
    columns = src.columns
    rows = src.rows(rows_raw, rates)
    grand_total = 0.0
    grand_billable = 0.0
    util_sum = 0.0
    util_count = 0
    for r in rows_raw:
        grand_total += float(r.total_sum)
        grand_billable += float(r.billable_sum)
        util_pct = _utilization_pct(r)
        if util_pct is not None:
            util_sum += util_pct
            util_count += 1

    avg_util = round(util_sum / util_count, 1) if util_count > 0 else 0.0

    summary = {
        "Avg Utilization %": f"{avg_util:.1f}%",
        "Total Billable Hours": f"{grand_billable:.1f}",
        "Total Logged Hours": f"{grand_total:.1f}",
    }

    return schemas.ReportOut(
        report_type="utilization",
        from_date=str(from_date),
        to_date=str(to_date),
        columns=columns,
        rows=rows,
        summary=summary,
    )


def _utilization_pct(r) -> float | None:
    total = float(r.total_sum)
    return round(float(r.billable_sum) / total * 100, 1) if total > 0 else None


def _utilization_source(
    db: Session, current_user: models.User, access: crud.ReportAccess, payroll_scope: str,
    from_date: datetime.date, to_date: datetime.date, branch_id: uuid.UUID | None = None,
) -> ReportSource:
    company_id = current_user.company_id
    # crud.report_access: whose data this caller may see (None = everyone).
    visible_ids = access.employee_ids

    billable_sum = func.coalesce(
        func.sum(case((models.WorkEntry.is_billable == True, models.WorkEntry.hours), else_=0)), 0  # noqa: E712
    ).label("billable_sum")
    total_sum = func.coalesce(func.sum(models.WorkEntry.hours), 0).label("total_sum")

    stmt = (
        select(
            models.Employee.id,
            models.Employee.first_name,
            models.Employee.last_name,
            models.Department.name.label("dept_name"),
            billable_sum,
            total_sum,
        )
        .outerjoin(
            models.Timesheet,
            models.Timesheet.employee_id == models.Employee.id,
        )
        .outerjoin(
            models.WorkEntry,
            (models.WorkEntry.timesheet_id == models.Timesheet.id)
            & (models.WorkEntry.entry_date >= from_date)
            & (models.WorkEntry.entry_date <= to_date),
        )
        .outerjoin(models.Department, models.Department.id == models.Employee.department_id)
        .where(models.Employee.company_id == company_id)
        .group_by(
            models.Employee.id,
            models.Employee.first_name,
            models.Employee.last_name,
            models.Department.name,
        )
        .order_by(models.Employee.first_name, models.Employee.id)
    )

    if branch_id is not None:
        stmt = stmt.where(models.Employee.branch_id == branch_id)
    if visible_ids is not None:
        stmt = stmt.where(models.Employee.id.in_(visible_ids))

    columns = ["Employee", "Department", "Total Hrs", "Billable Hrs", "Utilization %"]
    # Pay data: only for org-wide payroll access (same gate as the payroll report).
    show_cost = payroll_scope == "org"
    if show_cost:
        columns.append("Est. Cost")

    def fmt(r, rates) -> list[str]:
        total = float(r.total_sum)
        util_pct = _utilization_pct(r)
        row = [
            f"{r.first_name} {r.last_name or ''}".strip(),
            r.dept_name or "—",
            f"{total:.1f}",
            f"{float(r.billable_sum):.1f}",
            f"{util_pct:.1f}%" if util_pct is not None else "—",
        ]
        if show_cost:
            row.append(_est_cost(rates, r.id, total))
        return row

    return ReportSource(
        columns=columns, stmt=stmt, format_row=fmt,
        prepare=lambda raw: _hourly_rates(db, [r.id for r in raw]) if show_cost else {},
    )


@router.get("/recruitment", response_model=schemas.ReportOut)
def recruitment_report(
    from_date: datetime.date,
    to_date: datetime.date,
    branch_id: uuid.UUID | None = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    access: crud.ReportAccess = Depends(require_report("recruitment")),
) -> schemas.ReportOut:
    src = _recruitment_source(db, current_user, access, from_date, to_date, branch_id=branch_id)
    openings, lookups = src.fetch(db)

    if not openings:
        return schemas.ReportOut(
            report_type="recruitment",
            from_date=str(from_date),
            to_date=str(to_date),
            columns=src.columns,
            rows=[],
            summary={"Open Positions": "0", "Total Applications": "0", "Conversion Rate": "0.0%"},
        )

    columns = src.columns
    rows = src.rows(openings, lookups)
    total_applications = sum(lookups["apps"].get(o.id, 0) for o in openings)
    total_offers = sum(lookups["offers"].get(o.id, 0) for o in openings)
    open_positions = sum(1 for o in openings if o.status == "open")

    # M-39: conversion = hires / applications (offers reported separately).
    total_hires = sum(lookups["hires"].values())
    conversion_rate = (
        round(total_hires / total_applications * 100, 1) if total_applications > 0 else 0.0
    )

    summary = {
        "Open Positions": str(open_positions),
        "Total Applications": str(total_applications),
        "Offers": str(total_offers),
        "Hires": str(total_hires),
        "Conversion Rate": f"{conversion_rate:.1f}%",
    }

    return schemas.ReportOut(
        report_type="recruitment",
        from_date=str(from_date),
        to_date=str(to_date),
        columns=columns,
        rows=rows,
        summary=summary,
    )


def _recruitment_source(
    db: Session, current_user: models.User, access: crud.ReportAccess,
    from_date: datetime.date, to_date: datetime.date, branch_id: uuid.UUID | None = None,
) -> ReportSource:
    company_id = current_user.company_id

    # Job openings posted within the date range -- "team" scope limits to
    # openings in the caller's visible employees' own departments.
    opening_stmt = (
        select(models.JobOpening)
        .where(models.JobOpening.company_id == company_id)
        .where(models.JobOpening.posted_date >= from_date)
        .where(models.JobOpening.posted_date <= to_date)
        .order_by(models.JobOpening.posted_date.desc(), models.JobOpening.id)
    )
    if branch_id is not None:
        opening_stmt = opening_stmt.where(models.JobOpening.branch_id == branch_id)
    visible_ids = access.employee_ids
    if visible_ids is not None:
        dept_ids = select(models.Employee.department_id).where(
            models.Employee.id.in_(visible_ids)
        )
        opening_stmt = opening_stmt.where(models.JobOpening.department_id.in_(dept_ids))

    def fmt(o, lookups) -> list[str]:
        return [
            o.title,
            lookups["depts"].get(o.department_id, "—") if o.department_id else "—",
            o.status,
            str(o.vacancies),
            str(lookups["apps"].get(o.id, 0)),
            str(lookups["interviews"].get(o.id, 0)),
            str(lookups["offers"].get(o.id, 0)),
        ]

    return ReportSource(
        columns=["Role", "Department", "Status", "Vacancies", "Applications", "Interviews", "Offers"],
        stmt=opening_stmt, format_row=fmt, scalars=True,
        prepare=lambda openings: _recruitment_lookups(db, openings),
    )


def _recruitment_lookups(db: Session, openings: list) -> dict:
    """Per-opening application / interview / offer / hire counts and the
    department names, for a set of openings."""
    opening_ids = [o.id for o in openings]

    # Count applications per opening
    app_stmt = (
        select(
            models.JobApplication.opening_id,
            func.count(models.JobApplication.id).label("app_count"),
        )
        .where(models.JobApplication.opening_id.in_(opening_ids))
        .group_by(models.JobApplication.opening_id)
    )
    apps_by_opening: dict[uuid.UUID, int] = {
        row.opening_id: int(row.app_count)
        for row in db.execute(app_stmt).all()
    }

    # Collect all application ids for this set of openings (for interview/offer counts)
    all_app_stmt = (
        select(models.JobApplication.id, models.JobApplication.opening_id)
        .where(models.JobApplication.opening_id.in_(opening_ids))
    )
    all_apps = db.execute(all_app_stmt).all()
    app_id_to_opening: dict[uuid.UUID, uuid.UUID] = {row.id: row.opening_id for row in all_apps}
    all_app_ids = list(app_id_to_opening.keys())

    # Count interviews per application_id, then map to opening
    interviews_by_opening: dict[uuid.UUID, int] = {}
    offers_by_opening: dict[uuid.UUID, int] = {}
    hires_by_opening: dict[uuid.UUID, int] = {}

    if all_app_ids:
        iv_stmt = (
            select(
                models.Interview.application_id,
                func.count(models.Interview.id).label("iv_count"),
            )
            .where(models.Interview.application_id.in_(all_app_ids))
            .group_by(models.Interview.application_id)
        )
        for row in db.execute(iv_stmt).all():
            oid = app_id_to_opening[row.application_id]
            interviews_by_opening[oid] = interviews_by_opening.get(oid, 0) + int(row.iv_count)

        # M-39: an offer is an application that has an hcm_offers row, or
        # that ever reached the offer stage (offer / preboarding / hired --
        # a hired application moved on from 'offer', which is why counting
        # stage == 'offer' showed 0 after a hire). Counted once per application.
        offered_apps = select(models.Offer.application_id).where(
            models.Offer.application_id.in_(all_app_ids)
        )
        _hired = func.coalesce(models.JobApplication.status, models.JobApplication.stage) == "hired"
        offer_stmt = (
            select(
                models.JobApplication.opening_id,
                func.count(models.JobApplication.id).label("offer_count"),
                func.count(models.JobApplication.id).filter(_hired).label("hire_count"),
            )
            .where(models.JobApplication.opening_id.in_(opening_ids))
            .where(models.JobApplication.deleted_at.is_(None))
            .where(
                models.JobApplication.id.in_(offered_apps)
                | func.coalesce(models.JobApplication.status, models.JobApplication.stage).in_(
                    ("offer", "preboarding", "hired")
                )
            )
            .group_by(models.JobApplication.opening_id)
        )
        for row in db.execute(offer_stmt).all():
            offers_by_opening[row.opening_id] = int(row.offer_count)
            hires_by_opening[row.opening_id] = int(row.hire_count)

    # Department name lookup
    dept_ids = list({o.department_id for o in openings if o.department_id is not None})
    dept_names: dict[uuid.UUID, str] = {}
    if dept_ids:
        dept_stmt = (
            select(models.Department.id, models.Department.name)
            .where(models.Department.id.in_(dept_ids))
        )
        for row in db.execute(dept_stmt).all():
            dept_names[row.id] = row.name

    return {"apps": apps_by_opening, "interviews": interviews_by_opening, "offers": offers_by_opening,
            "hires": hires_by_opening, "depts": dept_names}


@router.get("/leave", response_model=schemas.ReportOut)
def leave_report(
    from_date: datetime.date,
    to_date: datetime.date,
    branch_id: uuid.UUID | None = None,
    department_id: uuid.UUID | None = None,
    designation_id: uuid.UUID | None = None,
    manager_id: list[uuid.UUID] | None = Query(default=None),
    employee_id: list[uuid.UUID] | None = Query(default=None),
    status: str | None = None,
    compare_previous: bool = False,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    access: crud.ReportAccess = Depends(require_report("leave")),
) -> schemas.ReportOut:
    """Leave Requests -- any request OVERLAPPING [from_date, to_date] (not
    just ones starting inside it), so a multi-day leave spanning the range
    boundary is still counted."""
    company_id = current_user.company_id
    company_tz = crud.company_tzinfo(db, company_id)
    # crud.report_access: whose data this caller may see (None = everyone).
    visible_ids = access.employee_ids

    def _compute(f_date: datetime.date, t_date: datetime.date):
        return db.execute(_leave_stmt(
            company_id, f_date, t_date, visible_ids,
            employee_id, department_id, designation_id, manager_id, branch_id, status,
        )).all()

    src = _leave_source(
        db, current_user, access, from_date, to_date, branch_id=branch_id, department_id=department_id,
        designation_id=designation_id, manager_id=manager_id, employee_id=employee_id, status=status,
    )
    rows_raw, days_by_request = src.fetch(db)
    columns = src.columns
    rows = src.rows(rows_raw, days_by_request)
    status_counts: dict[str, float] = {}
    type_days: dict[str, float] = {}
    dept_days: dict[str, float] = {}
    daily_submitted: dict[datetime.date, float] = {}
    approved_days = 0.0

    for r in rows_raw:
        lr = r.LeaveRequest
        days = days_by_request[lr.id]
        if lr.status == "approved":
            approved_days += days
        status_counts[lr.status] = status_counts.get(lr.status, 0) + 1
        type_days[r.leave_type_name] = type_days.get(r.leave_type_name, 0) + days
        dept_name = r.dept_name or "—"
        dept_days[dept_name] = dept_days.get(dept_name, 0) + days
        submitted_date = lr.created_at.astimezone(company_tz).date() if lr.created_at else lr.from_date
        daily_submitted[submitted_date] = daily_submitted.get(submitted_date, 0) + 1

    total_requests = len(rows_raw)
    pending = float(status_counts.get("pending", 0))
    summary = {
        "Total Requests": str(total_requests),
        "Approved Days": f"{approved_days:.1f}",
        "Pending": str(int(pending)),
    }

    charts = [
        rh.donut_chart(
            "Leave Status Breakdown", "Requests",
            [(s.replace("_", " ").title(), c) for s, c in sorted(status_counts.items())],
        ),
        rh.bar_chart("Leave Days by Type", "Days", sorted(type_days.items(), key=lambda kv: kv[0])),
        rh.bar_chart("Leave Days by Department", "Days", sorted(dept_days.items(), key=lambda kv: kv[0])),
        rh.line_chart(
            "Leave Requests Submitted", "Requests",
            rh.bucket_daily_values(daily_submitted, from_date, to_date),
        ),
    ]

    comparison = None
    if compare_previous:
        prev_from, prev_to = rh.previous_period(from_date, to_date)
        prev_rows = _compute(prev_from, prev_to)
        prev_approved_days = sum(
            float(r.LeaveRequest.days) for r in prev_rows if r.LeaveRequest.status == "approved"
        )
        prev_pending = sum(1 for r in prev_rows if r.LeaveRequest.status == "pending")
        comparison = rh.build_comparison(
            {"Total Requests": float(total_requests), "Approved Days": approved_days, "Pending": pending},
            {
                "Total Requests": float(len(prev_rows)),
                "Approved Days": prev_approved_days,
                "Pending": float(prev_pending),
            },
        )

    return schemas.ReportOut(
        report_type="leave",
        from_date=str(from_date),
        to_date=str(to_date),
        columns=columns,
        rows=rows,
        summary=summary,
        charts=charts,
        comparison=comparison,
    )


def _leave_stmt(
    company_id, f_date: datetime.date, t_date: datetime.date, visible_ids,
    employee_id, department_id, designation_id, manager_id, branch_id, status,
):
    stmt = (
        select(
            models.LeaveRequest,
            models.Employee.first_name,
            models.Employee.last_name,
            models.Branch.name.label("branch_name"),
            models.Department.name.label("dept_name"),
            models.LeaveType.name.label("leave_type_name"),
        )
        .join(models.Employee, models.Employee.id == models.LeaveRequest.employee_id)
        .join(models.LeaveType, models.LeaveType.id == models.LeaveRequest.leave_type_id)
        .outerjoin(models.Branch, models.Branch.id == models.Employee.branch_id)
        .outerjoin(models.Department, models.Department.id == models.Employee.department_id)
        .where(
            models.LeaveRequest.company_id == company_id,
            models.LeaveRequest.from_date <= t_date,
            models.LeaveRequest.to_date >= f_date,
        )
        .order_by(models.LeaveRequest.from_date.desc(), models.LeaveRequest.id)
    )
    stmt = _employee_dimension_filters(
        stmt, employee_id, department_id, designation_id, manager_id, branch_id
    )
    if status is not None:
        stmt = stmt.where(models.LeaveRequest.status == status)
    if visible_ids is not None:
        stmt = stmt.where(models.Employee.id.in_(visible_ids))
    return stmt


def _leave_days_in_range(db: Session, lr, from_date: datetime.date, to_date: datetime.date) -> float:
    """The request's days that fall inside [from_date, to_date] -- a leave
    overlapping the range only counts its days within it."""
    from .. import leave_policy

    full = float(lr.days)
    if lr.from_date >= from_date and lr.to_date <= to_date:
        return full
    emp = db.get(models.Employee, lr.employee_id)
    if emp is None:
        return full
    whole = leave_policy.compute_leave_days(db, emp.company_id, emp, lr.from_date, lr.to_date, lr.is_half_day)
    part = leave_policy.compute_leave_days(db, emp.company_id, emp, max(lr.from_date, from_date),
                                           min(lr.to_date, to_date), lr.is_half_day)
    return round(full * part / whole, 2) if whole > 0 else 0.0


def _leave_source(
    db: Session, current_user: models.User, access: crud.ReportAccess,
    from_date: datetime.date, to_date: datetime.date,
    branch_id: uuid.UUID | None = None, department_id: uuid.UUID | None = None,
    designation_id: uuid.UUID | None = None, manager_id: list[uuid.UUID] | None = None,
    employee_id: list[uuid.UUID] | None = None, status: str | None = None,
) -> ReportSource:
    """Leave Requests -- any request OVERLAPPING [from_date, to_date]."""
    def fmt(r, days_by_request) -> list[str]:
        lr = r.LeaveRequest
        half_day_str = (
            f"{lr.half_day_period.title()} Half" if lr.is_half_day and lr.half_day_period
            else ("Yes" if lr.is_half_day else "No")
        )
        return [
            f"{r.first_name} {r.last_name or ''}".strip(), r.dept_name or "—", r.branch_name or "—",
            r.leave_type_name, lr.from_date.isoformat(), lr.to_date.isoformat(),
            f"{days_by_request[lr.id]:.1f}", half_day_str, lr.status.replace("_", " ").title(),
        ]

    return ReportSource(
        columns=["Employee", "Department", "Branch", "Leave Type", "From", "To", "Days", "Half Day", "Status"],
        stmt=_leave_stmt(
            current_user.company_id, from_date, to_date, access.employee_ids,
            employee_id, department_id, designation_id, manager_id, branch_id, status,
        ),
        format_row=fmt,
        prepare=lambda raw: {
            r.LeaveRequest.id: _leave_days_in_range(db, r.LeaveRequest, from_date, to_date) for r in raw
        },
    )


@router.get("/regularization", response_model=schemas.ReportOut)
def regularization_report(
    from_date: datetime.date,
    to_date: datetime.date,
    branch_id: uuid.UUID | None = None,
    department_id: uuid.UUID | None = None,
    designation_id: uuid.UUID | None = None,
    manager_id: list[uuid.UUID] | None = Query(default=None),
    employee_id: list[uuid.UUID] | None = Query(default=None),
    status: str | None = None,
    compare_previous: bool = False,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    access: crud.ReportAccess = Depends(require_report("regularization")),
) -> schemas.ReportOut:
    company_id = current_user.company_id
    company_tz = crud.company_tzinfo(db, company_id)
    # crud.report_access: whose data this caller may see (None = everyone).
    visible_ids = access.employee_ids

    def _compute(f_date: datetime.date, t_date: datetime.date):
        return db.execute(_regularization_stmt(
            company_id, f_date, t_date, visible_ids,
            employee_id, department_id, designation_id, manager_id, branch_id, status,
        )).all()

    src = _regularization_source(
        db, current_user, access, from_date, to_date, branch_id=branch_id, department_id=department_id,
        designation_id=designation_id, manager_id=manager_id, employee_id=employee_id, status=status,
        company_tz=company_tz,
    )
    rows_raw, _ctx = src.fetch(db)
    columns = src.columns
    rows = src.rows(rows_raw, _ctx)
    status_counts: dict[str, float] = {}
    dept_counts: dict[str, float] = {}
    daily_counts: dict[datetime.date, float] = {}

    for r in rows_raw:
        reg = r.AttendanceRegularization
        status_counts[reg.status] = status_counts.get(reg.status, 0) + 1
        dept_name = r.dept_name or "—"
        dept_counts[dept_name] = dept_counts.get(dept_name, 0) + 1
        daily_counts[reg.attendance_date] = daily_counts.get(reg.attendance_date, 0) + 1

    total_requests = len(rows_raw)
    approved = float(status_counts.get("approved", 0))
    pending = float(status_counts.get("pending", 0))
    summary = {
        "Total Requests": str(total_requests),
        "Approved": str(int(approved)),
        "Pending": str(int(pending)),
    }

    charts = [
        rh.donut_chart(
            "Regularization Status Breakdown", "Requests",
            [(s.replace("_", " ").title(), c) for s, c in sorted(status_counts.items())],
        ),
        rh.bar_chart("Regularizations by Department", "Requests", sorted(dept_counts.items())),
        rh.line_chart(
            "Regularization Requests Trend", "Requests",
            rh.bucket_daily_values(daily_counts, from_date, to_date),
        ),
    ]

    comparison = None
    if compare_previous:
        prev_from, prev_to = rh.previous_period(from_date, to_date)
        prev_rows = _compute(prev_from, prev_to)
        prev_status_counts: dict[str, float] = {}
        for r in prev_rows:
            prev_status_counts[r.AttendanceRegularization.status] = (
                prev_status_counts.get(r.AttendanceRegularization.status, 0) + 1
            )
        comparison = rh.build_comparison(
            {"Total Requests": float(total_requests), "Approved": approved, "Pending": pending},
            {
                "Total Requests": float(len(prev_rows)),
                "Approved": float(prev_status_counts.get("approved", 0)),
                "Pending": float(prev_status_counts.get("pending", 0)),
            },
        )

    return schemas.ReportOut(
        report_type="regularization",
        from_date=str(from_date),
        to_date=str(to_date),
        columns=columns,
        rows=rows,
        summary=summary,
        charts=charts,
        comparison=comparison,
    )


def _regularization_stmt(
    company_id, f_date: datetime.date, t_date: datetime.date, visible_ids,
    employee_id, department_id, designation_id, manager_id, branch_id, status,
):
    stmt = (
        select(
            models.AttendanceRegularization,
            models.Employee.first_name,
            models.Employee.last_name,
            models.Branch.name.label("branch_name"),
            models.Department.name.label("dept_name"),
        )
        .join(models.Employee, models.Employee.id == models.AttendanceRegularization.employee_id)
        .outerjoin(models.Branch, models.Branch.id == models.Employee.branch_id)
        .outerjoin(models.Department, models.Department.id == models.Employee.department_id)
        .where(
            models.Employee.company_id == company_id,
            models.AttendanceRegularization.attendance_date >= f_date,
            models.AttendanceRegularization.attendance_date <= t_date,
        )
        .order_by(models.AttendanceRegularization.attendance_date.desc(), models.AttendanceRegularization.id)
    )
    stmt = _employee_dimension_filters(
        stmt, employee_id, department_id, designation_id, manager_id, branch_id
    )
    if status is not None:
        stmt = stmt.where(models.AttendanceRegularization.status == status)
    if visible_ids is not None:
        stmt = stmt.where(models.Employee.id.in_(visible_ids))
    return stmt


def _regularization_source(
    db: Session, current_user: models.User, access: crud.ReportAccess,
    from_date: datetime.date, to_date: datetime.date,
    branch_id: uuid.UUID | None = None, department_id: uuid.UUID | None = None,
    designation_id: uuid.UUID | None = None, manager_id: list[uuid.UUID] | None = None,
    employee_id: list[uuid.UUID] | None = None, status: str | None = None,
    company_tz=None,
) -> ReportSource:
    if company_tz is None:
        company_tz = crud.company_tzinfo(db, current_user.company_id)

    def fmt(r, _ctx) -> list[str]:
        reg = r.AttendanceRegularization
        return [
            f"{r.first_name} {r.last_name or ''}".strip(), r.dept_name or "—", r.branch_name or "—",
            reg.attendance_date.isoformat(),
            reg.requested_in.astimezone(company_tz).strftime("%H:%M") if reg.requested_in else "—",
            reg.requested_out.astimezone(company_tz).strftime("%H:%M") if reg.requested_out else "—",
            reg.reason, reg.status.replace("_", " ").title(),
        ]

    return ReportSource(
        columns=["Employee", "Department", "Branch", "Date", "Requested In", "Requested Out", "Reason", "Status"],
        stmt=_regularization_stmt(
            current_user.company_id, from_date, to_date, access.employee_ids,
            employee_id, department_id, designation_id, manager_id, branch_id, status,
        ),
        format_row=fmt,
    )


@router.get("/work-entry", response_model=schemas.ReportOut)
def work_entry_report(
    from_date: datetime.date,
    to_date: datetime.date,
    branch_id: uuid.UUID | None = None,
    department_id: uuid.UUID | None = None,
    designation_id: uuid.UUID | None = None,
    manager_id: list[uuid.UUID] | None = Query(default=None),
    employee_id: list[uuid.UUID] | None = Query(default=None),
    project_id: uuid.UUID | None = None,
    status: str | None = None,
    compare_previous: bool = False,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    access: crud.ReportAccess = Depends(require_report("work-entry")),
) -> schemas.ReportOut:
    """Work Entry -- day-level task/hours log detail (pm_time_entries),
    distinct from the /timesheet report's per-employee×project totals:
    this one surfaces category mix, daily volume trend, and the
    containing Timesheet's submission-workflow status (draft / submitted /
    approved / rejected), not just billable-vs-non-billable hours."""
    company_id = current_user.company_id
    # crud.report_access: whose data this caller may see (None = everyone).
    visible_ids = access.employee_ids

    def _compute(f_date: datetime.date, t_date: datetime.date):
        return db.execute(_work_entry_stmt(
            company_id, f_date, t_date, visible_ids,
            employee_id, department_id, designation_id, manager_id, branch_id, project_id, status,
        )).all()

    src = _work_entry_source(
        db, current_user, access, from_date, to_date, branch_id=branch_id, department_id=department_id,
        designation_id=designation_id, manager_id=manager_id, employee_id=employee_id,
        project_id=project_id, status=status,
    )
    rows_raw, categories = src.fetch(db)
    columns = src.columns
    rows = src.rows(rows_raw, categories)
    category_hours: dict[str, float] = {}
    dept_hours: dict[str, float] = {}
    status_counts: dict[str, float] = {}
    daily_hours: dict[datetime.date, float] = {}
    total_hours = 0.0
    billable_hours = 0.0

    for r in rows_raw:
        we = r.WorkEntry
        hours = float(we.hours)
        total_hours += hours
        if we.is_billable:
            billable_hours += hours
        category = _work_entry_category(we, categories)
        category_hours[category] = category_hours.get(category, 0) + hours
        dept_name = r.dept_name or "—"
        dept_hours[dept_name] = dept_hours.get(dept_name, 0) + hours
        status_counts[r.timesheet_status] = status_counts.get(r.timesheet_status, 0) + 1
        daily_hours[we.entry_date] = daily_hours.get(we.entry_date, 0) + hours

    summary = {
        "Total Hours": f"{total_hours:.1f}",
        "Billable Hours": f"{billable_hours:.1f}",
        "Entries": str(len(rows_raw)),
    }

    charts = [
        rh.donut_chart(
            "Work Entry Category Breakdown", "Hours",
            sorted(category_hours.items(), key=lambda kv: -kv[1]),
        ),
        rh.bar_chart("Hours Logged by Department", "Hours", sorted(dept_hours.items())),
        rh.donut_chart(
            "Timesheet Status Breakdown", "Entries",
            [(s.replace("_", " ").title(), c) for s, c in sorted(status_counts.items())],
        ),
        rh.line_chart(
            "Daily Hours Logged Trend", "Hours",
            rh.bucket_daily_values(daily_hours, from_date, to_date),
        ),
    ]

    comparison = None
    if compare_previous:
        prev_from, prev_to = rh.previous_period(from_date, to_date)
        prev_rows = _compute(prev_from, prev_to)
        prev_total = sum(float(r.WorkEntry.hours) for r in prev_rows)
        prev_billable = sum(float(r.WorkEntry.hours) for r in prev_rows if r.WorkEntry.is_billable)
        comparison = rh.build_comparison(
            {"Total Hours": total_hours, "Billable Hours": billable_hours, "Entries": float(len(rows_raw))},
            {"Total Hours": prev_total, "Billable Hours": prev_billable, "Entries": float(len(prev_rows))},
        )

    return schemas.ReportOut(
        report_type="work_entry",
        from_date=str(from_date),
        to_date=str(to_date),
        columns=columns,
        rows=rows,
        summary=summary,
        charts=charts,
        comparison=comparison,
    )


def _work_entry_stmt(
    company_id, f_date: datetime.date, t_date: datetime.date, visible_ids,
    employee_id, department_id, designation_id, manager_id, branch_id, project_id, status,
):
    stmt = (
        select(
            models.WorkEntry,
            models.Employee.first_name,
            models.Employee.last_name,
            models.Branch.name.label("branch_name"),
            models.Department.name.label("dept_name"),
            models.Project.name.label("project_name"),
            models.Project.code.label("project_code"),
            models.Timesheet.status.label("timesheet_status"),
            # A task-board card linked to the entry (its title is the
            # task name when the entry has no typed task name).
            models.TaskBoardCard.title.label("task_title"),
        )
        .join(models.Timesheet, models.Timesheet.id == models.WorkEntry.timesheet_id)
        .join(models.Employee, models.Employee.id == models.Timesheet.employee_id)
        .outerjoin(models.Project, models.Project.id == models.WorkEntry.project_id)
        .outerjoin(models.TaskBoardCard, models.TaskBoardCard.id == models.WorkEntry.task_id)
        .outerjoin(models.Branch, models.Branch.id == models.Employee.branch_id)
        .outerjoin(models.Department, models.Department.id == models.Employee.department_id)
        .where(
            models.Employee.company_id == company_id,
            models.WorkEntry.entry_date >= f_date,
            models.WorkEntry.entry_date <= t_date,
        )
        .order_by(models.WorkEntry.entry_date.desc(), models.WorkEntry.id)
    )
    stmt = _employee_dimension_filters(
        stmt, employee_id, department_id, designation_id, manager_id, branch_id
    )
    if project_id is not None:
        stmt = stmt.where(models.WorkEntry.project_id == project_id)
    if status is not None:
        stmt = stmt.where(models.Timesheet.status == status)
    if visible_ids is not None:
        stmt = stmt.where(models.Employee.id.in_(visible_ids))
    return stmt


def _work_entry_category(we, categories: dict) -> str:
    return categories[we.category] if we.category else "Uncategorized"


def _work_entry_source(
    db: Session, current_user: models.User, access: crud.ReportAccess,
    from_date: datetime.date, to_date: datetime.date,
    branch_id: uuid.UUID | None = None, department_id: uuid.UUID | None = None,
    designation_id: uuid.UUID | None = None, manager_id: list[uuid.UUID] | None = None,
    employee_id: list[uuid.UUID] | None = None, project_id: uuid.UUID | None = None,
    status: str | None = None,
) -> ReportSource:
    company_id = current_user.company_id

    def fmt(r, categories) -> list[str]:
        we = r.WorkEntry
        return [
            f"{r.first_name} {r.last_name or ''}".strip(), r.dept_name or "—", r.branch_name or "—",
            we.entry_date.isoformat(), r.project_code or "—", r.project_name or "—",
            (we.task_name or "").strip() or (r.task_title or "").strip() or "—",
            (we.description or "").strip() or "—",
            _work_entry_category(we, categories), f"{float(we.hours):.1f}",
            "Yes" if we.is_billable else "No", r.timesheet_status.replace("_", " ").title(),
        ]

    return ReportSource(
        # Task / Description: the entry's full task name and description, never
        # shortened (the screen wraps them; CSV / PDF export carry them whole).
        columns=["Employee", "Department", "Branch", "Date", "Project ID", "Project", "Task", "Description",
                 "Category", "Hours", "Billable", "Timesheet Status"],
        stmt=_work_entry_stmt(
            company_id, from_date, to_date, access.employee_ids,
            employee_id, department_id, designation_id, manager_id, branch_id, project_id, status,
        ),
        format_row=fmt,
        # Form Configuration: the company's configured Category label per value.
        prepare=lambda raw: {
            c: form_config.option_label(db, company_id, "work_entry.category", c)
            for c in {r.WorkEntry.category for r in raw if r.WorkEntry.category}
        },
    )


@router.get("/people", response_model=schemas.ReportOut)
def people_report(
    from_date: datetime.date,
    to_date: datetime.date,
    branch_id: uuid.UUID | None = None,
    department_id: uuid.UUID | None = None,
    designation_id: uuid.UUID | None = None,
    manager_id: list[uuid.UUID] | None = Query(default=None),
    employee_id: list[uuid.UUID] | None = Query(default=None),
    status: str | None = None,
    compare_previous: bool = False,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    access: crud.ReportAccess = Depends(require_report("people")),
) -> schemas.ReportOut:
    """People / Workforce -- Total Headcount is always a CURRENT snapshot
    (this schema has no historical point-in-time headcount table to ask
    "as of to_date" honestly), but New Joiners and Exits are genuinely
    scoped to [from_date, to_date] (date_of_joining / an approved exit
    request's last_working_day, respectively), so those two -- and only
    those two -- are the ones compared period-over-period below."""
    company_id = current_user.company_id
    # crud.report_access: whose data this caller may see (None = everyone).
    visible_ids = access.employee_ids

    src = _people_source(
        db, current_user, access, from_date, to_date, branch_id=branch_id, department_id=department_id,
        designation_id=designation_id, manager_id=manager_id, employee_id=employee_id, status=status,
    )
    all_rows, _ctx = src.fetch(db)
    columns = src.columns
    rows = src.rows(all_rows, _ctx)
    dept_counts: dict[str, float] = {}
    branch_counts: dict[str, float] = {}
    designation_counts: dict[str, float] = {}
    gender_counts: dict[str, float] = {}
    type_counts: dict[str, float] = {}
    daily_joiners: dict[datetime.date, float] = {}

    # Chart buckets from the same formatted cells the table shows.
    for r, row in zip(all_rows, rows):
        _name, _code, dept_name, branch_name, designation_name, gender, emp_type = row[:7]
        dept_counts[dept_name] = dept_counts.get(dept_name, 0) + 1
        branch_counts[branch_name] = branch_counts.get(branch_name, 0) + 1
        designation_counts[designation_name] = designation_counts.get(designation_name, 0) + 1
        gender_counts[gender] = gender_counts.get(gender, 0) + 1
        type_counts[emp_type] = type_counts.get(emp_type, 0) + 1
        if from_date <= r.date_of_joining <= to_date:
            daily_joiners[r.date_of_joining] = daily_joiners.get(r.date_of_joining, 0) + 1

    def _new_joiner_count(f_date: datetime.date, t_date: datetime.date) -> int:
        s = select(func.count(models.Employee.id)).where(
            models.Employee.company_id == company_id,
            models.Employee.date_of_joining >= f_date,
            models.Employee.date_of_joining <= t_date,
        )
        s = _employee_dimension_filters(s, employee_id, department_id, designation_id, manager_id, branch_id)
        if visible_ids is not None:
            s = s.where(models.Employee.id.in_(visible_ids))
        return int(db.scalar(s) or 0)

    def _exit_count(f_date: datetime.date, t_date: datetime.date) -> int:
        s = (
            select(func.count(models.ExitRequestModel.id))
            .join(models.Employee, models.Employee.id == models.ExitRequestModel.employee_id)
            .where(
                models.Employee.company_id == company_id,
                models.ExitRequestModel.status == "approved",
                models.ExitRequestModel.last_working_day.is_not(None),
                models.ExitRequestModel.last_working_day >= f_date,
                models.ExitRequestModel.last_working_day <= t_date,
            )
        )
        s = _employee_dimension_filters(s, employee_id, department_id, designation_id, manager_id, branch_id)
        if visible_ids is not None:
            s = s.where(models.Employee.id.in_(visible_ids))
        return int(db.scalar(s) or 0)

    new_joiners = _new_joiner_count(from_date, to_date)
    exits_in_period = _exit_count(from_date, to_date)
    total_headcount = len(all_rows)

    summary = {
        "Total Headcount": str(total_headcount),
        "New Joiners (Period)": str(new_joiners),
        "Exits (Period)": str(exits_in_period),
    }

    charts = [
        rh.bar_chart("Headcount by Department", "Employees", sorted(dept_counts.items())),
        rh.bar_chart("Headcount by Branch", "Employees", sorted(branch_counts.items())),
        rh.bar_chart("Headcount by Designation", "Employees", sorted(designation_counts.items())),
        rh.donut_chart("Gender Breakdown", "Employees", sorted(gender_counts.items())),
        rh.donut_chart("Employment Type Breakdown", "Employees", sorted(type_counts.items())),
        rh.line_chart(
            "New Joiners Trend", "Joiners",
            rh.bucket_daily_values(daily_joiners, from_date, to_date),
        ),
    ]

    comparison = None
    if compare_previous:
        prev_from, prev_to = rh.previous_period(from_date, to_date)
        comparison = rh.build_comparison(
            {"New Joiners (Period)": float(new_joiners), "Exits (Period)": float(exits_in_period)},
            {
                "New Joiners (Period)": float(_new_joiner_count(prev_from, prev_to)),
                "Exits (Period)": float(_exit_count(prev_from, prev_to)),
            },
        )

    return schemas.ReportOut(
        report_type="people",
        from_date=str(from_date),
        to_date=str(to_date),
        columns=columns,
        rows=rows,
        summary=summary,
        charts=charts,
        comparison=comparison,
    )


def _people_source(
    db: Session, current_user: models.User, access: crud.ReportAccess,
    from_date: datetime.date, to_date: datetime.date,
    branch_id: uuid.UUID | None = None, department_id: uuid.UUID | None = None,
    designation_id: uuid.UUID | None = None, manager_id: list[uuid.UUID] | None = None,
    employee_id: list[uuid.UUID] | None = None, status: str | None = None,
) -> ReportSource:
    stmt = (
        select(
            models.Employee.id,
            models.Employee.first_name,
            models.Employee.last_name,
            models.Employee.employee_code,
            models.Employee.gender,
            models.Employee.employment_type,
            models.Employee.status,
            models.Employee.date_of_joining,
            models.Branch.name.label("branch_name"),
            models.Department.name.label("dept_name"),
            models.Designation.name.label("designation_name"),
        )
        .outerjoin(models.Branch, models.Branch.id == models.Employee.branch_id)
        .outerjoin(models.Department, models.Department.id == models.Employee.department_id)
        .outerjoin(models.Designation, models.Designation.id == models.Employee.designation_id)
        .where(models.Employee.company_id == current_user.company_id)
        .order_by(models.Employee.first_name, models.Employee.id)
    )
    stmt = _employee_dimension_filters(
        stmt, employee_id, department_id, designation_id, manager_id, branch_id
    )
    if status is not None:
        stmt = stmt.where(func.lower(models.Employee.status) == status.strip().lower())
    if access.employee_ids is not None:
        stmt = stmt.where(models.Employee.id.in_(access.employee_ids))

    def fmt(r, _ctx) -> list[str]:
        return [
            f"{r.first_name} {r.last_name or ''}".strip(), r.employee_code, r.dept_name or "—",
            r.branch_name or "—", r.designation_name or "—", (r.gender or "Not specified").title(),
            r.employment_type.replace("_", " ").title(), r.date_of_joining.isoformat(),
            r.status.replace("_", " ").title(),
        ]

    return ReportSource(
        columns=["Employee", "Code", "Department", "Branch", "Designation", "Gender", "Employment Type",
                 "Date of Joining", "Status"],
        stmt=stmt, format_row=fmt,
    )


# Report handler name -> its ReportSource builder (report_export.py streams
# these for background exports; the handlers above build from the same ones).
REPORT_SOURCES: dict[str, Callable[..., ReportSource]] = {
    "attendance_report": _attendance_source,
    "timesheet_report": _timesheet_source,
    "payroll_report": _payroll_source,
    "project_report": _project_source,
    "performance_report": _performance_source,
    "utilization_report": _utilization_source,
    "recruitment_report": _recruitment_source,
    "leave_report": _leave_source,
    "regularization_report": _regularization_source,
    "work_entry_report": _work_entry_source,
    "people_report": _people_source,
}


@router.get("/access", response_model=schemas.ReportAccessOut)
def report_access_info(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
) -> schemas.ReportAccessOut:
    """The caller's Reports access (crud.report_access): which report types
    they may open and whose data they see -- the screen shows exactly
    these cards, and hides the people filters for a "self" scope."""
    access = crud.report_access(db, current_user)
    return schemas.ReportAccessOut(
        scope=access.scope,
        report_types=list(access.report_types),
        employee_count=None if access.employee_ids is None else len(access.employee_ids),
    )


_CSV_NUMBER_LIKE = re.compile(r"^[+-]?[\d\s().,-]+$")


def csv_field(value) -> str:
    """Same rules as the app's old client-side export (lib/core/utils/
    csv_export.dart): formula-injection guard (a cell starting with = + - @
    that isn't a plain number / phone number gets a leading '), RFC 4180
    quoting."""
    v = "" if value is None else str(value)
    if v and v[0] in "=+-@" and not _CSV_NUMBER_LIKE.match(v):
        v = "'" + v
    if any(ch in v for ch in (",", '"', "\n", "\r")):
        return '"' + v.replace('"', '""') + '"'
    return v


def iter_csv(columns: list[str], rows: list[list], batch_rows: int = 2000):
    """UTF-8 with BOM + CRLF (Excel opens it with the rupee sign / accents
    intact), yielded in batches so the response streams instead of being
    built whole."""
    yield ("﻿" + ",".join(csv_field(c) for c in columns) + "\r\n").encode("utf-8")
    buf: list[str] = []
    for row in rows:
        buf.append(",".join(csv_field(c) for c in row))
        if len(buf) >= batch_rows:
            yield ("\r\n".join(buf) + "\r\n").encode("utf-8")
            buf.clear()
    if buf:
        yield ("\r\n".join(buf) + "\r\n").encode("utf-8")


@router.post("/export/csv")
def export_report_csv(
    payload: schemas.ReportCsvExportRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """The report the caller is viewing as a CSV download, produced on the
    server (Performance & Scalability Guide s7): same access rule and same
    data as /export/pdf -- the report is re-run for the caller; nothing
    client-supplied is written."""
    if payload.report_type not in report_export.REPORT_TYPES:
        raise HTTPException(status_code=422, detail="Unknown report type.")
    if not crud.report_access(db, current_user).allows(payload.report_type):
        raise HTTPException(status_code=403, detail="You don't have access to this report.")
    drill = None
    if payload.drill_down_column and payload.drill_down_value is not None:
        drill = (payload.drill_down_column, payload.drill_down_value)
    data = report_export.build_report_data(db, current_user, payload.report_type, payload.params, drill)
    slug = re.sub(r"[^a-z0-9]+", "-", payload.title.lower()).strip("-") or "report"
    filename = f"{slug}-{datetime.date.today().isoformat()}.csv"
    return StreamingResponse(
        iter_csv(data["columns"], data["rows"]),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Row-Count": str(len(data["rows"])),
            "Access-Control-Expose-Headers": "Content-Disposition, X-Row-Count",
        },
    )


# ── Background exports (Performance & Scalability Guide s7) ────────────────
# Export -> job row -> worker (app/report_export_jobs.py) writes the CSV in
# 5,000-row batches -> owner notified -> owner downloads. /export/csv above
# stays for small / scripted exports.

def _export_job_out(job: models.ReportExportJob) -> schemas.ReportExportJobOut:
    return schemas.ReportExportJobOut(
        id=job.id, report_type=job.report_type, title=job.title, format=job.format,
        status=job.status, file_name=job.file_name, file_size=job.file_size,
        row_count=job.row_count, error=job.error, created_at=job.created_at,
        started_at=job.started_at, finished_at=job.finished_at, expires_at=job.expires_at,
        download_url=f"/api/reports/export-jobs/{job.id}/download" if job.status == "done" else None,
    )


def _own_export_job(db: Session, current_user: models.User, job_id: uuid.UUID) -> models.ReportExportJob:
    """Only the user who asked for the export sees it -- anyone else 404s."""
    job = db.get(models.ReportExportJob, job_id)
    if job is None or job.user_id != current_user.id or job.company_id != current_user.company_id:
        raise HTTPException(status_code=404, detail="Export not found.")
    return job


@router.post("/export-jobs", response_model=schemas.ReportExportJobOut, status_code=202)
def create_export_job(
    payload: schemas.ReportCsvExportRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
) -> schemas.ReportExportJobOut:
    """Queues a CSV or Excel (payload.format) export of the report the
    caller is viewing (same body, same access rule as /export/csv) and
    returns at once; poll
    GET /export-jobs/{id} (or wait for the "Your export is ready"
    notification), then download."""
    from .. import report_export_jobs as jobs
    from ..database import get_session_tenant_slug

    if payload.report_type not in report_export.REPORT_TYPES:
        raise HTTPException(status_code=422, detail="Unknown report type.")
    if not crud.report_access(db, current_user).allows(payload.report_type):
        raise HTTPException(status_code=403, detail="You don't have access to this report.")
    params = {k: str(v) for k, v in payload.params.items() if v is not None}
    rh.check_date_range(report_export._date(params.get("from_date")), report_export._date(params.get("to_date")))
    tenant_slug = get_session_tenant_slug(db)
    if not tenant_slug:
        raise HTTPException(status_code=400, detail="Exports need a company workspace.")
    J = models.ReportExportJob
    active = db.scalar(
        select(func.count()).select_from(J)
        .where(J.user_id == current_user.id, J.status.in_(("queued", "running")))
    )
    if (active or 0) >= jobs.MAX_ACTIVE_JOBS_PER_USER:
        raise HTTPException(status_code=429, detail="You already have exports in progress. "
                                                    "Wait for one to finish and try again.")
    slug = re.sub(r"[^a-z0-9]+", "-", payload.title.lower()).strip("-") or "report"
    fmt = payload.format if payload.format in jobs.FORMATS else "csv"
    job = J(
        id=uuid.uuid4(), company_id=current_user.company_id, user_id=current_user.id,
        report_type=payload.report_type, title=payload.title, format=fmt,
        request={"params": params, "drill_down_column": payload.drill_down_column,
                 "drill_down_value": payload.drill_down_value},
        status="queued", attempts=0,
        file_name=f"{slug}-{datetime.date.today().isoformat()}.{jobs.FORMATS[fmt][0]}",
        created_at=datetime.datetime.now(datetime.timezone.utc),
    )
    db.add(job)
    db.commit()
    jobs.submit(tenant_slug, job.id)
    return _export_job_out(job)


@router.get("/export-jobs/{job_id}", response_model=schemas.ReportExportJobOut)
def get_export_job(
    job_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
) -> schemas.ReportExportJobOut:
    return _export_job_out(_own_export_job(db, current_user, job_id))


@router.get("/export-jobs/{job_id}/download")
def download_export_job(
    job_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """The finished file -- owner only (bearer auth like every API call;
    the file lives outside the /media entity folders, or in the export
    bucket, streamed through here -- app/export_storage.py)."""
    from .. import export_storage
    from .. import report_export_jobs as jobs

    job = _own_export_job(db, current_user, job_id)
    if job.status == "expired":
        raise HTTPException(status_code=410, detail="This export has expired. Export the report again.")
    if job.status != "done" or not job.file_path:
        raise HTTPException(status_code=409, detail="This export isn't ready yet.")
    ext, media_type = jobs.FORMATS.get(job.format, jobs.FORMATS["csv"])
    response = export_storage.get_storage().download_response(
        job.file_path, job.file_name or f"{job.id}.{ext}", media_type,
        {"X-Row-Count": str(job.row_count or 0),
         "Access-Control-Expose-Headers": "Content-Disposition, X-Row-Count",
         "Cache-Control": "private, no-store"},
    )
    if response is None:
        raise HTTPException(status_code=410, detail="This export has expired. Export the report again.")
    return response


@router.post("/export/pdf")
def export_report_pdf(
    payload: schemas.ReportPdfExportRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Renders the report the caller is viewing into a branded PDF
    (company logo + letterhead, KPI tiles, charts, detail table, page
    numbers). L-24: needs the reports permission, and the columns / rows /
    summary / charts are produced here by re-running [payload.report_type]
    for the caller (report_export.build_report_data) -- client-supplied
    rows are never printed. Title / subtitle / period / filter labels are
    display text only (HTML-escaped by the renderer)."""
    if payload.report_type not in report_export.REPORT_TYPES:
        raise HTTPException(status_code=422, detail="Unknown report type.")
    # Same rule as opening the report (crud.report_access).
    if not crud.report_access(db, current_user).allows(payload.report_type):
        raise HTTPException(status_code=403, detail="You don't have access to this report.")
    drill = None
    if payload.drill_down_column and payload.drill_down_value is not None:
        drill = (payload.drill_down_column, payload.drill_down_value)
    data = report_export.build_report_data(db, current_user, payload.report_type, payload.params, drill)
    doc = payload.model_dump(include={"title", "subtitle", "period_label", "generated_at", "filters"})
    doc.update(data)
    company = db.get(models.Company, current_user.company_id)
    generated_by = current_user.full_name or current_user.email
    try:
        pdf_bytes = report_pdf_renderer.render_report_pdf(doc, company, generated_by)
    except Exception as exc:  # noqa: BLE001 - renderer/Chromium failure
        raise HTTPException(status_code=500, detail="Couldn't generate the PDF. Please try again.") from exc
    slug = re.sub(r"[^a-z0-9]+", "-", payload.title.lower()).strip("-") or "report"
    filename = f"{slug}-{datetime.date.today().isoformat()}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
