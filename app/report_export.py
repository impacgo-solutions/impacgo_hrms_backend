"""L-24: server-side data for POST /api/reports/export/pdf.

The PDF renders only what the server itself produces for the caller: the
request names a report (`report_type`) and the query parameters the screen
used (`params`); the report's own handler is re-run here with the caller's
identity -- so its permission checks, reporting scope (team / org), payroll
gate (H-15) and row visibility apply unchanged -- and its columns / rows /
summary / charts are what gets printed. Client-supplied rows are ignored.
An optional `drill_down` (column + exact value) narrows the server rows the
same way the screen's chart drill-down does.
"""

from __future__ import annotations

import datetime
import inspect
import re
import typing

from fastapi import HTTPException
from fastapi.params import Depends as DependsParam
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.orm import Session

from . import crud, models, report_helpers as rh

# report_type -> GET handler in routers/reports.py returning schemas.ReportOut
_REPORT_OUT_TYPES = {
    "attendance": "attendance_report",
    "timesheet": "timesheet_report",
    "payroll": "payroll_report",
    "project": "project_report",
    "performance": "performance_report",
    "utilization": "utilization_report",
    "recruitment": "recruitment_report",
    "leave": "leave_report",
    "regularization": "regularization_report",
    "work-entry": "work_entry_report",
    "work_entry": "work_entry_report",
    "people": "people_report",
}
JSON_REPORT_TYPES = ("compliance", "overtime", "leave-withdrawals")
REPORT_TYPES = tuple(sorted(set(_REPORT_OUT_TYPES) | set(JSON_REPORT_TYPES)))


def _is_list_hint(hint) -> bool:
    """list[...] or list[...] | None."""
    if typing.get_origin(hint) is list:
        return True
    return any(typing.get_origin(a) is list for a in typing.get_args(hint))


def _call_handler(fn, db: Session, user: models.User, params: dict[str, str]):
    """Calls a FastAPI GET handler directly (see _handler_kwargs)."""
    return fn(**_handler_kwargs(fn, db, user, params))


def _handler_kwargs(fn, db: Session, user: models.User, params: dict[str, str]) -> dict:
    """The arguments FastAPI would pass [fn]: query params are parsed with the
    handler's own annotations (bad value -> 422), dependencies the reports
    use are resolved for [user] (so the access gate runs here). A
    multi-value filter (e.g. employee_id, manager_id) arrives
    comma-separated; a single id is a one-item list."""
    from . import deps

    hints = typing.get_type_hints(fn)
    kwargs = {}
    for name, p in inspect.signature(fn).parameters.items():
        if name == "db":
            kwargs[name] = db
        elif name == "current_user":
            kwargs[name] = user
        elif name == "scope":
            kwargs[name] = deps.get_reports_scope(user=user, db=db)
        elif name == "payroll_scope":
            kwargs[name] = deps.get_payroll_scope(user=user, db=db)
        elif name == "access" and isinstance(p.default, DependsParam):
            # deps.require_report(<type>): the same Reports access gate and
            # data scope as opening the report.
            kwargs[name] = p.default.dependency(user=user, db=db)
        elif isinstance(p.default, DependsParam):
            raise HTTPException(status_code=500, detail="Report export is not available for this report.")
        else:
            default = p.default
            if hasattr(default, "default"):  # Query(...) FieldInfo
                default = default.default
            raw = params.get(name)
            if raw is None or raw == "":
                if default is inspect.Parameter.empty or default is ...:
                    raise HTTPException(status_code=422, detail=f"Missing report parameter: {name}")
                kwargs[name] = default
                continue
            hint = hints.get(name, str)
            value = [s.strip() for s in raw.split(",") if s.strip()] if _is_list_hint(hint) else raw
            try:
                kwargs[name] = TypeAdapter(hint).validate_python(value)
            except ValidationError:
                raise HTTPException(status_code=422, detail=f"Invalid report parameter: {name}")
            pattern = None
            for meta in getattr(p.default, "metadata", []) or []:
                pattern = getattr(meta, "pattern", None) or pattern
            if pattern:
                import re

                if not re.match(pattern, str(raw)):
                    raise HTTPException(status_code=422, detail=f"Invalid report parameter: {name}")
    return kwargs


# ── formatting for the three JSON (non-ReportOut) reports ───────────────────

def _cap_words(s: str | None) -> str:
    if not s:
        return "—"
    return " ".join(w[:1].upper() + w[1:] for w in s.replace("_", " ").split(" "))


def _hours(v) -> str:
    if v is None:
        return "—"
    v = float(v)
    return f"{int(v) if v == int(v) else v} h"


def _inr(v) -> str:
    from .routers.reports import _fmt_inr

    return _fmt_inr(float(v or 0))


class _Fmt:
    def __init__(self, tz: datetime.tzinfo):
        self.tz = tz

    def dt(self, v) -> str:
        if not v:
            return "—"
        if isinstance(v, str):
            v = datetime.datetime.fromisoformat(v)
        if v.tzinfo is not None:
            v = v.astimezone(self.tz)
        return v.strftime("%d %b %Y, %I:%M %p")

    def time(self, v) -> str:
        if not v:
            return "—"
        if v.tzinfo is not None:
            v = v.astimezone(self.tz)
        return v.strftime("%I:%M %p")


def _compliance(out, f: _Fmt):
    cols = ["Employee", "Employee ID", "Department", "Reporting Manager", "Date", "Exception",
            "Expected", "Actual", "Regularization", "Notification", "Status", "Resolution", "Details"]
    rows = []
    for r in out.rows:
        expected = f"{r.expected} ({f.dt(r.expected_at)})" if r.expected_at else (r.expected or "—")
        at = r.manager_notified_at or r.employee_notified_at
        notified = (r.notification_status or "—") + (f" · {f.dt(at)}" if at else "")
        resolution = f"{r.resolution or 'Resolved'} · {f.dt(r.resolved_at)}" if r.status == "resolved" else "Open"
        rows.append([r.employee_name, r.employee_code or "", r.department or "", r.reporting_manager_name or "—",
                     r.exception_date.isoformat(), r.exception_label, expected, f.dt(r.actual_at),
                     _cap_words(r.regularization_status), notified, _cap_words(r.status), resolution, r.details or ""])
    summary = {"Exceptions": str(out.total), "Open": str(out.open), "Resolved": str(out.resolved)}
    return cols, rows, summary


def _leave_withdrawals(out: dict, f: _Fmt):
    cols = ["Employee", "Employee ID", "Department", "Reporting Manager", "Leave Type", "Leave Dates",
            "Days", "Requested On", "Reason", "Status", "Approver", "Decided On", "Decision Notes",
            "Restored Balance", "Leave Now", "Withdrawal Attempts"]
    rows = []
    for r in out["rows"]:
        dates = r["from_date"] if r["from_date"] == r["to_date"] else f"{r['from_date']} – {r['to_date']}"
        rows.append([r["employee_name"], r.get("employee_code") or "", r.get("department") or "",
                     r.get("reporting_manager_name") or "—", r["leave_type"], dates, f"{r['days']}",
                     f.dt(r.get("requested_at")), r.get("reason") or "", _cap_words(r.get("status")),
                     r.get("approver_name") or "—", f.dt(r.get("decided_at")), r.get("decision_notes") or "—",
                     "—" if r.get("restored_days") is None else f"{r['restored_days']} day(s)",
                     _cap_words(r.get("leave_status_now")), f"{r.get('attempt_count', '')}"])
    summary = {"Requests": str(out["total"]), "Pending": str(out["pending"]), "Approved": str(out["approved"]),
               "Rejected": str(out["rejected"]), "Restored": f"{out['restored_days']} day(s)"}
    return cols, rows, summary


def _overtime(out, f: _Fmt):
    cols = ["Employee", "Employee ID", "Department", "Reporting Manager", "Date", "Day Type",
            "Requested Hours", "Approved Hours", "Scheduled Start–End", "Actual Clock In–Out", "Worked",
            "Missed Punches", "Session", "Status", "Approval", "Compensation"]
    day_types = {"holiday": "Holiday", "weekly_off": "Weekly off", "working": "Working day"}
    rows = []
    for r in out.rows:
        if r.status == "pending" or r.decided_at is None:
            approval = "—"
        else:
            notes = (r.decision_notes or "").strip()
            approval = f"{r.approver_name} · {f.dt(r.decided_at)}" + (f' · "{notes}"' if notes else "")
        if r.compensation_status is None:
            comp = "—"
        elif r.compensation_status == "skipped":
            comp = "Not compensated"
        elif r.compensation_mode == "comp_off":
            d = float(r.leave_days or 0)
            comp = f"{int(d) if d == int(d) else d} day(s) comp-off"
        else:
            comp = f"{_inr(r.amount)} · " + (
                (r.payroll_period or "payroll") if r.compensation_status == "in_payroll" else "next payroll")
        rows.append([
            r.employee_name, r.employee_code or "", r.department or "", r.reporting_manager_name or "—",
            r.work_date.isoformat(), day_types.get(r.day_type or "", "—"), _hours(r.requested_hours),
            _hours(r.approved_hours),
            "—" if r.planned_start is None else f"{f.time(r.planned_start)} – {f.time(r.planned_end)}",
            "—" if r.actual_start is None else f"{f.time(r.actual_start)} – {f.time(r.actual_end)}",
            r.actual_duration or "—", r.missed_punches or "—", _cap_words(r.session_status),
            _cap_words(r.status), approval, comp,
        ])
    summary = {
        "Requests": str(out.total_requests), "Approved": str(out.approved_requests),
        "Requested hours": _hours(out.total_requested_hours), "Approved hours": _hours(out.total_approved_hours),
        "Hours worked": out.total_worked, "Missed clock-ins": str(out.missed_clock_ins),
        "Missed clock-outs": str(out.missed_clock_outs), "Overtime pay": _inr(out.total_amount),
        "Comp-off credited": f"{out.total_leave_days} day(s)",
    }
    return cols, rows, summary


def build_report_data(
    db: Session, user: models.User, report_type: str, params: dict[str, str],
    drill_down: tuple[str, str] | None = None,
) -> dict:
    """{columns, rows, summary: [{label, value}], charts} -- server data only."""
    params = {k: str(v) for k, v in (params or {}).items() if v is not None}
    rh.check_date_range(_date(params.get("from_date")), _date(params.get("to_date")))
    charts: list[dict] = []
    if report_type in _REPORT_OUT_TYPES:
        from .routers import reports as reports_router

        out = _call_handler(getattr(reports_router, _REPORT_OUT_TYPES[report_type]), db, user, params)
        columns, rows = list(out.columns), [list(r) for r in out.rows]
        summary = dict(out.summary or {})
        charts = [c.model_dump(mode="json") for c in (out.charts or [])]
    else:
        f = _Fmt(crud.company_tzinfo(db, user.company_id))
        if report_type == "compliance":
            from .routers import compliance as compliance_router

            # The export carries every row up to EXPORT_ROW_LIMIT (the
            # screen shows the newest SCREEN_ROW_LIMIT).
            export_params = {**params, "row_limit": str(compliance_router.EXPORT_ROW_LIMIT)}
            columns, rows, summary = _compliance(
                _call_handler(compliance_router.compliance_report, db, user, export_params), f)
        elif report_type == "overtime":
            from .routers import overtime_settings

            export_params = {**params, "row_limit": str(overtime_settings.REPORT_EXPORT_ROW_LIMIT)}
            columns, rows, summary = _overtime(
                _call_handler(overtime_settings.overtime_report, db, user, export_params), f)
        elif report_type == "leave-withdrawals":
            from .routers import leave_withdrawals

            export_params = {**params, "row_limit": str(leave_withdrawals.REPORT_EXPORT_ROW_LIMIT)}
            columns, rows, summary = _leave_withdrawals(
                _call_handler(leave_withdrawals.leave_withdrawal_report, db, user, export_params), f)
        else:
            raise HTTPException(status_code=422, detail="Unknown report type.")
    keep = _drill_filter(columns, drill_down)
    if keep is not None:
        rows = [r for r in rows if keep(r)]
    return {
        "columns": columns,
        "rows": rows,
        "summary": [{"label": k, "value": str(v)} for k, v in summary.items()],
        "charts": charts,
    }


def _drill_filter(columns: list[str], drill_down: tuple[str, str] | None):
    """Row predicate for a chart drill-down (column + exact value), or None.
    Same as the screen: an unknown column = no drill-down."""
    if drill_down is None:
        return None
    column, value = drill_down
    if column not in columns:
        return None
    idx = columns.index(column)
    return lambda r: idx < len(r) and r[idx] == value


# Reports whose export is NOT read from the DB in batches: their rows come
# from another module's typed handler (compliance / overtime / leave
# withdrawals) that already caps the export at its *_EXPORT_ROW_LIMIT
# (50,000) and computes its totals from the same rows. They stay on the
# in-memory path (build_report_data) and are only written in batches.
IN_MEMORY_REPORT_TYPES = JSON_REPORT_TYPES


def iter_report_batches(
    db: Session, user: models.User, report_type: str, params: dict[str, str],
    drill_down: tuple[str, str] | None = None, batch_rows: int = 5000,
):
    """(columns, iterator of row batches) for a background export: the
    same rows, in the same order, formatted by the same code as
    build_report_data (the screen / PDF / synchronous CSV), but read from
    the DB [batch_rows] at a time (ReportSource.iter_batches: a server-side
    cursor on the report's own query), so a large export never holds the
    whole result. Access checks / parameter validation run before this
    returns; the iterator must be consumed inside [db]'s transaction."""
    params = {k: str(v) for k, v in (params or {}).items() if v is not None}
    rh.check_date_range(_date(params.get("from_date")), _date(params.get("to_date")))
    if report_type in _REPORT_OUT_TYPES:
        from .routers import reports as reports_router

        name = _REPORT_OUT_TYPES[report_type]
        kwargs = _handler_kwargs(getattr(reports_router, name), db, user, params)
        source_fn = reports_router.REPORT_SOURCES[name]
        accepted = inspect.signature(source_fn).parameters
        source = source_fn(**{k: v for k, v in kwargs.items() if k in accepted})
        columns = list(source.columns)
        batches = source.iter_batches(db, batch_rows)
    elif report_type in IN_MEMORY_REPORT_TYPES:
        data = build_report_data(db, user, report_type, params, drill_down)
        rows = data["rows"]
        return data["columns"], (rows[i:i + batch_rows] for i in range(0, len(rows), batch_rows))
    else:
        raise HTTPException(status_code=422, detail="Unknown report type.")
    keep = _drill_filter(columns, drill_down)
    if keep is None:
        return columns, batches
    return columns, ([r for r in batch if keep(r)] for batch in batches)


# ── Excel (.xlsx) output ────────────────────────────────────────────────────

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def write_xlsx(fileobj, columns: list[str], rows, sheet_title: str = "Report") -> None:
    """Writes the report as a one-sheet workbook with openpyxl's write-only
    (streaming) writer: rows go to a temp file as they arrive, so memory
    stays flat however many rows there are. Same columns and cell values
    as the CSV (every cell is the report's display text); a value that
    looks like a formula is stored as text, never evaluated. [rows] may be
    any iterable (e.g. a generator over export batches)."""
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Font

    wb = Workbook(write_only=True)
    title = re.sub(r"[\[\]:*?/\\]", " ", sheet_title or "Report").strip()[:31] or "Report"
    ws = wb.create_sheet(title=title)
    ws.freeze_panes = "A2"
    bold = Font(bold=True)

    def cell(value, header: bool = False):
        # Excel's cell limit is 32,767 characters; control characters are
        # not allowed in the XML.
        text = ILLEGAL_CHARACTERS_RE.sub("", "" if value is None else str(value))[:32767]
        c = WriteOnlyCell(ws, value=text)
        c.data_type = "s"  # literal text, even "=..." (no formula injection)
        if header:
            c.font = bold
        return c

    ws.append([cell(c, header=True) for c in columns])
    for row in rows:
        ws.append([cell(v) for v in row])
    wb.save(fileobj)


def _date(v: str | None) -> datetime.date | None:
    if not v:
        return None
    try:
        return datetime.date.fromisoformat(v[:10])
    except ValueError:
        return None

