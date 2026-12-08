"""Payroll redesign: pay-run workspace, salary-setup previews, holds,
payout / statutory files, My Pay and the payslip template gallery.

Same gates as the neighbouring routes in routers/payroll.py:
reads -> _require_payroll_view (org payroll scope or View on Payroll),
changes -> _require_payroll_edit, approve / send back -> the payroll
"approve" action, self-service -> the caller's own released pay. Every
query is scoped to the caller's company. Logic: app/payroll_workspace.py.
"""

from __future__ import annotations

import io
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from .. import crud, models, payroll_period, schemas, schemas_payroll
from .. import payroll_workspace as pw
from ..database import get_db
from ..deps import get_current_user, get_payroll_scope, require_module_enabled, require_permission_or_action
from .payroll import _owned_run, _require_payroll_edit, _require_payroll_view, _state_error

router = APIRouter(
    prefix="/api", tags=["payroll-workspace"],
    dependencies=[Depends(require_module_enabled("payroll"))],
)

_require_payroll_approve = require_permission_or_action("payroll_process", "payroll", "approve")


def _ws_error(exc: pw.WorkspaceError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=str(exc))


def _owned_slip(db: Session, company_id: uuid.UUID, slip_id: uuid.UUID):
    slip = db.get(models.SalarySlip, slip_id)
    run = db.get(models.PayrollRun, slip.payroll_run_id) if slip is not None else None
    if slip is None or run is None or run.company_id != company_id:
        raise HTTPException(status_code=404, detail="Payslip not found")
    return slip, run


# ── readiness / runs ─────────────────────────────────────────────────────────

@router.get("/payroll/readiness", response_model=schemas_payroll.ReadinessOut)
def payroll_readiness(
    year: int = Query(ge=2000, le=2100),
    month: int = Query(ge=1, le=12),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_view),
):
    """Pre-run checklist for a pay period: blockers (no salary, previous run
    not locked, statutory settings), warnings (no bank account -> salary
    held) and information (joins after the period, new joiners prorated,
    exits, rate-card freelancers), plus the period's facts."""
    return pw.readiness(db, current_user.company_id, year, month)


@router.get("/payroll/approvers", response_model=list[schemas_payroll.ApproverOut])
def payroll_approvers(
    run_id: uuid.UUID | None = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_edit),
):
    """Who can approve payroll (for the "Send for approval" picker); with
    run_id, the user who generated that run is left out (two-person rule)."""
    exclude = current_user.id
    if run_id is not None:
        run = _owned_run(db, current_user.company_id, run_id)
        exclude = run.generated_by or current_user.id
    return pw.approvers(db, current_user.company_id, exclude_user_id=exclude)


@router.get("/payroll/runs/{run_id}", response_model=schemas.PayrollRunOut)
def get_payroll_run(
    run_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_view),
):
    """One run with names, review state, totals and the caller's
    can_approve / can_lock / can_mark_paid / ... flags."""
    return pw.enrich_run(db, _owned_run(db, current_user.company_id, run_id), current_user)


@router.get("/payroll/runs/{run_id}/summary", response_model=schemas_payroll.RunSummaryOut)
def payroll_run_summary(
    run_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_view),
):
    run = _owned_run(db, current_user.company_id, run_id)
    return pw.run_summary(db, run, current_user)


@router.get("/payroll/runs/{run_id}/register", response_model=schemas_payroll.RegisterOut)
def payroll_run_register(
    run_id: uuid.UUID,
    filter: str = Query(default="all", pattern="^(all|attention|changed|new|held|excluded)$"),  # noqa: A002
    q: str | None = Query(default=None, max_length=100),
    cursor: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_view),
):
    """Employee register of the run with month-over-month variance and reason
    chips; keyset-paged by employee name (next_cursor)."""
    run = _owned_run(db, current_user.company_id, run_id)
    try:
        return pw.run_register(db, run, filter, q, cursor, limit)
    except crud.InvalidCursor as exc:
        raise HTTPException(status_code=400, detail="Invalid pagination cursor") from exc


@router.get("/payroll/runs/{run_id}/register/export")
def export_payroll_register(
    run_id: uuid.UUID,
    format: str = Query(default="xlsx", pattern="^(xlsx|csv)$"),  # noqa: A002
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_permission_or_action("payroll_process", "payroll", "export")),
):
    """Payroll register (one row per payslip, one column per component) as
    .xlsx (default) or .csv -- the report export writer, formula-safe."""
    import csv

    from ..report_export import XLSX_MEDIA_TYPE, write_xlsx

    run = _owned_run(db, current_user.company_id, run_id)
    columns, rows = pw.register_export_rows(db, run)
    name = f"payroll-register-{run.period_year}-{run.period_month:02d}"
    if format == "csv":
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\r\n")
        w.writerow(columns)
        for r in rows:
            w.writerow([pw._csv_cell(v) for v in r])
        return Response(content=buf.getvalue().encode("utf-8-sig"), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})
    out = io.BytesIO()
    write_xlsx(out, columns, rows, sheet_title=f"Payroll {run.period_year}-{run.period_month:02d}")
    return Response(content=out.getvalue(), media_type=XLSX_MEDIA_TYPE,
                    headers={"Content-Disposition": f'attachment; filename="{name}.xlsx"'})


@router.get("/payroll/runs/{run_id}/activity", response_model=list[schemas_payroll.ActivityEvent])
def payroll_run_activity(
    run_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_view),
):
    """Chronological feed: created, generated, submitted (note), sent back
    (comment), approval voided, approved, locked, paid, salary held /
    released, statutory filed, bank file downloaded -- with actor names."""
    return pw.run_activity(db, _owned_run(db, current_user.company_id, run_id))


# ── maker-checker actions ───────────────────────────────────────────────────

@router.post("/payroll/runs/{run_id}/submit", response_model=schemas.PayrollRunOut)
def submit_payroll_run(
    run_id: uuid.UUID,
    payload: schemas_payroll.RunSubmitIn,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_edit),
):
    """Send a generated run for approval, with an optional note and approver
    (who is notified). The run stays 'processed' (review_state
    'pending_approval')."""
    run = _owned_run(db, current_user.company_id, run_id, lock=True)
    try:
        pw.submit_run(db, run, current_user, payload.note, payload.approver_user_id)
    except pw.WorkspaceError as exc:
        db.rollback()
        raise _ws_error(exc) from exc
    db.commit()
    return pw.enrich_run(db, run, current_user)


@router.post("/payroll/runs/{run_id}/send-back", response_model=schemas.PayrollRunOut)
def send_back_payroll_run(
    run_id: uuid.UUID,
    payload: schemas_payroll.RunSendBackIn,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_approve),
):
    """Checker returns the run to the maker with a required comment; an
    approved run loses its approval. The maker / submitter is notified."""
    run = _owned_run(db, current_user.company_id, run_id, lock=True)
    try:
        pw.send_back_run(db, run, current_user, payload.comment)
    except pw.WorkspaceError as exc:
        db.rollback()
        raise _ws_error(exc) from exc
    db.commit()
    db.refresh(run)
    return pw.enrich_run(db, run, current_user)


@router.post("/payroll/runs/{run_id}/publish", response_model=schemas_payroll.PublishResultOut)
def lock_and_publish_payroll_run(
    run_id: uuid.UUID,
    payload: schemas_payroll.RunPublishIn,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_edit),
):
    """Lock & publish (confirm must be true): locks the approved run (loan
    EMIs applied, period frozen), holds salaries of employees without a
    bank account, and returns what was published. Payslips become visible
    to employees now."""
    if not payload.confirm:
        raise HTTPException(status_code=422, detail="Confirm the lock: it can't be undone and publishes payslips "
                                                    "to employees.")
    run = _owned_run(db, current_user.company_id, run_id, lock=True)
    from sqlalchemy import func, select

    pending_recoveries = db.scalar(select(func.count(models.LoanRecovery.id)).where(
        models.LoanRecovery.payroll_run_id == run.id, models.LoanRecovery.applied_at.is_(None))) or 0
    try:
        payroll_period.lock_run(db, run, current_user)
    except payroll_period.PayrollStateError as exc:
        db.rollback()
        raise _state_error(exc) from exc
    auto = pw.auto_hold_missing_bank(db, run, current_user.id)
    db.commit()
    db.refresh(run)
    data = pw.RunData(db, run, with_prev=False)
    held = []
    for slip in data.slips.values():
        hold = data.holds.get(slip.id)
        if hold is not None:
            p = data.people.get(slip.employee_id)
            held.append({"employee": {"id": slip.employee_id, "name": p.name if p else "—",
                                      "code": p.code if p else None},
                         "slip_id": slip.id, "amount": pw._money(float(slip.net_pay) + float(slip.reimbursements_total
                                                                                            or 0)),
                         "reason": hold.reason, "source": hold.source})
    return {"run": pw.enrich_run(db, run, current_user),
            "period_label": pw.period_label(run.period_year, run.period_month),
            "payslips_published": len(data.slips), "visible_to_employees": True,
            "net_total": pw._money(sum(float(s.net_pay) for s in data.slips.values())),
            "payable_total": pw._money(sum(float(s.net_pay) + float(s.reimbursements_total or 0)
                                           for s in data.slips.values())),
            "held": held, "auto_held": len(auto), "loan_recoveries_applied": int(pending_recoveries)}


# ── holds ───────────────────────────────────────────────────────────────────

@router.post("/payroll/payslips/{slip_id}/hold", response_model=schemas_payroll.SalaryHoldOut, status_code=201)
def hold_salary(
    slip_id: uuid.UUID,
    payload: schemas_payroll.SalaryHoldIn,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_edit),
):
    """Hold one employee's salary on a run (reason required): the payslip is
    still published, the amount is left out of the bank file."""
    slip, run = _owned_slip(db, current_user.company_id, slip_id)
    try:
        hold = pw.hold_salary(db, current_user.id, slip, run, payload.reason)
    except pw.WorkspaceError as exc:
        db.rollback()
        raise _ws_error(exc) from exc
    db.commit()
    return pw.hold_out(db, hold)


@router.post("/payroll/payslips/{slip_id}/release", response_model=schemas_payroll.SalaryHoldOut)
def release_salary(
    slip_id: uuid.UUID,
    payload: schemas_payroll.SalaryReleaseIn | None = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_edit),
):
    slip, run = _owned_slip(db, current_user.company_id, slip_id)
    hold = pw.active_hold(db, slip.id)
    if hold is None:
        raise HTTPException(status_code=404, detail="This salary is not on hold.")
    try:
        pw.release_salary(db, current_user.id, hold, run, payload.note if payload else None)
    except pw.WorkspaceError as exc:
        db.rollback()
        raise _ws_error(exc) from exc
    db.commit()
    return pw.hold_out(db, hold)


# ── payout / statutory ──────────────────────────────────────────────────────

@router.post("/payroll/runs/{run_id}/mark-released-paid", response_model=schemas.PayrollRunOut)
def mark_released_salaries_paid(
    run_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_edit),
):
    """Paid run: mark the salaries that were released after payment (and are in
    the late bank file) as paid."""
    run = _owned_run(db, current_user.company_id, run_id, lock=True)
    try:
        pw.pay_released_salaries(db, run, current_user.id)
    except pw.WorkspaceError as exc:
        db.rollback()
        raise _ws_error(exc) from exc
    db.commit()
    db.refresh(run)
    return pw.enrich_run(db, run, current_user)


@router.get("/payroll/runs/{run_id}/bank-file")
def download_bank_file(
    run_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_permission_or_action("payroll_process", "payroll", "export")),
):
    """Bank advice CSV of a locked / paid run: Beneficiary Name, Account
    Number, IFSC, Amount, Narration, Employee Code, Bank Name. Held
    salaries and employees without bank details are excluded (counts in the
    X-Bank-File-* headers)."""
    run = _owned_run(db, current_user.company_id, run_id)
    try:
        content, info = pw.bank_file(db, run)
    except pw.WorkspaceError as exc:
        raise _ws_error(exc) from exc
    pw.audit_run(db, run, current_user.id, "bank_file", {"rows": info["rows"], "total": info["total"],
                                                         "held": info["held"]})
    db.commit()
    headers = {
        "Content-Disposition": f'attachment; filename="bank-advice-{run.period_year}-{run.period_month:02d}.csv"',
        "X-Bank-File-Rows": str(info["rows"]), "X-Bank-File-Total": f"{info['total']:.2f}",
        "X-Bank-File-Held": str(info["held"]), "X-Bank-File-Missing-Bank": str(info["missing_bank"]),
        "Access-Control-Expose-Headers": "X-Bank-File-Rows, X-Bank-File-Total, X-Bank-File-Held, "
                                         "X-Bank-File-Missing-Bank, Content-Disposition",
    }
    return Response(content=content.encode("utf-8"), media_type="text/csv", headers=headers)


@router.get("/payroll/runs/{run_id}/statutory", response_model=schemas_payroll.StatutoryOut)
def payroll_run_statutory(
    run_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_view),
):
    """TDS, PF, ESI and PT amounts of the run (employee + employer share),
    due dates and filed status."""
    run = _owned_run(db, current_user.company_id, run_id)
    return pw.statutory(db, run, crud.company_today(db, current_user.company_id))


@router.get("/payroll/statutory-settings")
def get_statutory_settings(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_view),
):
    """Which schemes the company runs (PF / ESI / Professional Tax) and the
    statutory rates and ceilings in force today."""
    return pw.statutory_settings(db, current_user.company_id, crud.company_today(db, current_user.company_id))


@router.put("/payroll/statutory-settings")
def put_statutory_settings(
    payload: schemas_payroll.StatutorySettingsIn,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_edit),
):
    changes = payload.model_dump(exclude_unset=True)
    try:
        pw.update_statutory_settings(db, current_user.company_id, current_user.id, changes)
    except pw.WorkspaceError as exc:
        db.rollback()
        raise _ws_error(exc) from exc
    db.commit()
    return pw.statutory_settings(db, current_user.company_id, crud.company_today(db, current_user.company_id))


@router.post("/payroll/statutory-rules")
def post_statutory_rule(
    payload: schemas_payroll.StatutoryRuleIn,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_edit),
):
    """Add a dated company rate / ceiling (wins over the built-in one from
    that date)."""
    try:
        pw.add_statutory_rule(db, current_user.company_id, current_user.id, payload.code, payload.value,
                              payload.effective_from, payload.note)
    except pw.WorkspaceError as exc:
        db.rollback()
        raise _ws_error(exc) from exc
    db.commit()
    return pw.statutory_settings(db, current_user.company_id, crud.company_today(db, current_user.company_id))


@router.delete("/payroll/statutory-rules/{rule_id}")
def remove_statutory_rule(
    rule_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_edit),
):
    try:
        pw.delete_statutory_rule(db, current_user.company_id, current_user.id, rule_id)
    except pw.WorkspaceError as exc:
        db.rollback()
        raise _ws_error(exc) from exc
    db.commit()
    return pw.statutory_settings(db, current_user.company_id, crud.company_today(db, current_user.company_id))


@router.post("/payroll/runs/{run_id}/statutory/{kind}", response_model=schemas_payroll.StatutoryOut)
def mark_payroll_statutory_filed(
    run_id: uuid.UUID,
    kind: str,
    payload: schemas_payroll.StatutoryFiledIn,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_edit),
):
    """Mark one statutory item (tds | pf | esi | pt) filed (filed=false undoes
    it), with an optional challan / acknowledgement reference."""
    run = _owned_run(db, current_user.company_id, run_id, lock=True)
    today = crud.company_today(db, current_user.company_id)
    try:
        pw.mark_statutory_filed(db, run, current_user.id, kind, payload.filed, payload.reference,
                                payload.filed_on, today)
    except pw.WorkspaceError as exc:
        db.rollback()
        raise _ws_error(exc) from exc
    db.commit()
    return pw.statutory(db, run, today)


# ── payslip compare ─────────────────────────────────────────────────────────

@router.get("/payroll/payslips/{slip_id}/compare", response_model=schemas_payroll.CompareOut)
def compare_payslip(
    slip_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    scope: str = Depends(get_payroll_scope),
):
    """Component-wise this payslip vs the employee's previous one, with the
    reasons and a plain-language "why". Self-scope: own released payslips
    only (and compared with the previous released one)."""
    slip, run = _owned_slip(db, current_user.company_id, slip_id)
    if scope == "self":
        if slip.employee_id != current_user.employee_id:
            raise HTTPException(status_code=403, detail="You don't have permission to view this")
        if run.status not in crud.RELEASED_RUN_STATES:
            raise HTTPException(status_code=404, detail="This payslip is not published yet.")
    return pw.compare_slip(db, slip, run, released_only=scope == "self")


# ── salary setup previews ───────────────────────────────────────────────────

@router.post("/payroll/salary-structures/preview", response_model=schemas_payroll.StructurePreviewOut)
def preview_salary_structure(
    payload: schemas_payroll.StructurePreviewIn,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_edit),
):
    """A structure (unsaved lines, or a saved structure_id) at sample CTCs:
    components monthly / yearly, gross, employee PF / ESI / PT / TDS, take-
    home, employer contributions and checks. Saves nothing."""
    company_id = current_user.company_id
    try:
        if payload.lines:
            lines = pw.preview_lines(db, company_id, [l.model_dump() for l in payload.lines])
        else:
            structure = db.get(models.SalaryStructure, payload.structure_id)
            if structure is None or structure.company_id != company_id:
                raise HTTPException(status_code=404, detail="Salary structure not found")
            lines = list(structure.lines)
    except pw.WorkspaceError as exc:
        raise _ws_error(exc) from exc
    pf_ceiling, auto_tds = pw.company_payroll_settings(db, company_id)
    flags = pw.company_flags(db, company_id)
    samples = [pw.structure_breakup(lines, float(c), pf_ceiling=pf_ceiling, auto_tds=auto_tds,
                                    regime=payload.regime, flags=flags) for c in payload.ctc_samples]
    ok = all(c["level"] != "error" for s in samples for c in s["checks"])
    return {"samples": samples, "ok": ok, "assumptions": pw.preview_assumptions(lines, auto_tds, payload.regime, flags=flags)}


@router.get("/payroll/salary-structure-assignments/current")
def current_salaries(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_view),
):
    """One row per employee who has a salary today: structure, annual CTC and
    the date it started. Powers "current salary" on the assign screen."""
    rows = pw.current_assignments(db, current_user.company_id, crud.company_today(db, current_user.company_id))
    return {"items": [{**r, "employee_id": str(r["employee_id"]), "structure_id": str(r["structure_id"]),
                       "from_date": r["from_date"].isoformat()} for r in rows]}


@router.post("/payroll/salary-structure-assignments/preview", response_model=schemas_payroll.AssignmentBatchOut)
def preview_salary_assignments(
    payload: schemas_payroll.AssignmentBatchIn,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_edit),
):
    """Per employee: recommended structure, breakup, take-home, status
    (ready | error | not_needed) and arrears for back-dated dates. Saves
    nothing."""
    rows = pw.assignment_preview(db, current_user.company_id, payload.rows,
                                 crud.company_today(db, current_user.company_id))
    return _batch_out(rows)


@router.post("/payroll/salary-structure-assignments/bulk", response_model=schemas_payroll.AssignmentBatchOut)
def bulk_assign_salaries(
    payload: schemas_payroll.AssignmentBatchIn,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_edit),
):
    """Saves every ready row in ONE transaction (each row isolated in a
    savepoint) and returns per-row results: saved (assignment_id) | error |
    skipped (not needed). Open generated runs are refreshed."""
    rows = pw.assignment_bulk_save(db, current_user.company_id, current_user.id, payload.rows,
                                   crud.company_today(db, current_user.company_id))
    db.commit()
    return _batch_out(rows)


def _batch_out(rows: list) -> dict:
    return {"rows": rows, "ready": sum(1 for r in rows if r["status"] == "ready"),
            "errors": sum(1 for r in rows if r["status"] == "error"),
            "not_needed": sum(1 for r in rows if r["status"] in ("not_needed", "skipped")),
            "saved": sum(1 for r in rows if r["status"] == "saved")}


# ── employee self-service ───────────────────────────────────────────────────

@router.get("/payroll/my-pay", response_model=schemas_payroll.MyPayOut)
def my_pay(
    fy: int | None = Query(default=None, ge=2000, le=2100, description="Financial year start year, e.g. 2026"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """The caller's own pay: latest released payslip with the change vs last
    month, CTC split, YTD for the financial year, payslips of that year
    (locked / paid runs only), to-dos and empty-state reasons."""
    employee = db.get(models.Employee, current_user.employee_id) if current_user.employee_id else None
    if employee is None or employee.company_id != current_user.company_id:
        raise HTTPException(status_code=404, detail="No employee record is linked to your login.")
    return pw.my_pay(db, employee, fy)


# ── payslip templates ───────────────────────────────────────────────────────

@router.get("/payroll/payslip-templates/gallery")
def payslip_template_gallery(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_edit),
) -> dict:
    """Layouts (name, description, features, html / css, Form V check), the
    company's saved templates with their Form V check, the active one, and
    the show / hide options the preview understands."""
    return pw.template_gallery(db, db.get(models.Company, current_user.company_id))


@router.post("/payroll/payslip-templates/preview", response_model=schemas_payroll.PayslipTemplatePreviewV2Out)
def preview_payslip_template_v2(
    payload: schemas_payroll.PayslipTemplatePreviewV2In,
    pdf: bool = False,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(_require_payroll_edit),
):
    """Render a template (html_body / template_id / layout_key / the active
    one / the standard layout) for a real employee (slip_id, else latest
    payslip, else projected from the salary structure) with show / hide
    options, plus the Form V completeness check. pdf=true returns the PDF."""
    from .. import template_design_layouts as L
    from ..payslip_html_renderer import build_payslip_placeholders, render_payslip_html, validate_template_html
    from ..template_designs_more import PAYSLIP_THEMES

    company = db.get(models.Company, current_user.company_id)
    employee = db.get(models.Employee, payload.employee_id)
    if employee is None or employee.company_id != company.id:
        raise HTTPException(status_code=404, detail="Employee not found")
    source = {"kind": None, "template_id": None, "layout_key": None}
    if payload.html_body:
        html, css = payload.html_body, payload.css_styles or ""
        source["kind"] = "html"
    elif payload.template_id is not None:
        row = next((t for t in crud.list_payslip_html_templates(db, company.id) if t.id == payload.template_id), None)
        if row is None:
            raise HTTPException(status_code=404, detail="Payslip template not found")
        html, css = row.html_body, row.css_styles
        source.update(kind="template", template_id=row.id)
    elif payload.layout_key:
        theme = next((t for t in PAYSLIP_THEMES if t["key"] == payload.layout_key), None)
        if theme is None:
            raise HTTPException(status_code=404, detail="Unknown payslip layout")
        html, css = L.PAYSLIP_LAYOUT, theme["css"]
        source.update(kind="layout", layout_key=theme["key"])
    else:
        active = crud.get_payslip_html_template(db, company.id)
        if active is not None and active.is_active:
            html, css = active.html_body, active.css_styles
            source.update(kind="active", template_id=active.id)
        else:
            html, css = L.PAYSLIP_LAYOUT, PAYSLIP_THEMES[0]["css"]
            source.update(kind="default", layout_key=PAYSLIP_THEMES[0]["key"])
    error = validate_template_html(html, css)
    if error:
        raise HTTPException(status_code=400, detail=error)
    if payload.slip_id is not None:
        slip, _run = _owned_slip(db, company.id, payload.slip_id)
        if slip.employee_id != employee.id:
            raise HTTPException(status_code=422, detail="That payslip belongs to another employee.")
        slip_id, data_source = slip.id, "payslip"
    else:
        slip_id = crud.get_latest_salary_slip_id_for_employee(db, employee.id)
        data_source = "payslip" if slip_id else None
    detail = crud.get_salary_slip_detail(db, slip_id) if slip_id else crud.projected_salary_slip_detail(db, employee.id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Employee not found")
    data_source = data_source or detail.get("projected") or "none"
    placeholders = build_payslip_placeholders(detail, company)
    form_v = pw.form_v_check(html, employee)
    html, css, placeholders = pw.apply_preview_options(html, css, placeholders, payload.options, db, employee)
    rendered = render_payslip_html(html, css, placeholders)
    if pdf:
        from ..template_rendering import preview_pdf_response
        return preview_pdf_response(rendered, f"payslip-{employee.employee_code or employee.first_name}.pdf")
    return {"rendered_html": rendered, "source": source, "data_source": data_source, "form_v": form_v,
            "pdf_password": {"enabled": payload.options.pan_password,
                             "hint": "The PDF opens with the employee's PAN in capital letters."
                             if payload.options.pan_password else None}}
