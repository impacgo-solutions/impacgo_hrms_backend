"""Leave Withdrawal -- an employee asks to revoke their pending / approved
leave; decided through the same Reporting Manager approval workflow as
Leave Apply (crud.can_decide_request_configurable / decide_configurable_
request with doctype "leave_withdrawal": the employee's reporting manager(s),
or a configured multi-step chain, plus the company-wide leave approvers).

The leave stays exactly as it is until the withdrawal is APPROVED. Then the
leave (and every auto-split leg of it) becomes "withdrawn" and the days of
every leg that had been approved go back to the balance -- exactly once
(the withdrawal row records restored_days; a decided withdrawal can't be
decided again). A REJECTED withdrawal changes nothing. Attendance's leave
gate (crud.get_blocking_leave_window) only blocks approved leave, so a
withdrawn leave no longer blocks Check In / Check Out.
"""

from __future__ import annotations

import datetime
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy import tuple_ as sa_tuple
from sqlalchemy.orm import Session

from .. import attendance_rules, crud, leave_policy, models, notification_settings
from ..database import get_db
from ..deps import MAX_LIST_LIMIT, get_current_user, plain_param, require_module_enabled, require_report

router = APIRouter(prefix="/api", tags=["leave"], dependencies=[Depends(require_module_enabled("leave"))])

# Leave Withdrawal report: rows on screen vs. rows in the CSV / PDF export.
REPORT_SCREEN_ROW_LIMIT = 5000
REPORT_EXPORT_ROW_LIMIT = 50000
DOCTYPE = "leave_withdrawal"
WITHDRAWABLE = ("pending", "l1_approved", "sent_back", "approved")


class LeaveWithdrawalCreate(BaseModel):
    # Optional: blank / omitted is stored as "" (the column is NOT NULL).
    reason: str | None = Field(default=None, max_length=2000)


class LeaveWithdrawalDecision(BaseModel):
    status: str = Field(pattern="^(approved|rejected)$")
    decision_notes: str | None = Field(default=None, max_length=2000)


class LeaveWithdrawalOut(BaseModel):
    id: uuid.UUID
    employee_id: uuid.UUID
    employee_name: str
    employee_code: str | None = None
    department: str | None = None
    reporting_manager_name: str | None = None
    leave_request_id: uuid.UUID
    leave_type: str
    from_date: datetime.date
    to_date: datetime.date
    days: float
    is_half_day: bool = False
    leave_status_before: str
    leave_status_now: str
    reason: str
    status: str
    requested_at: datetime.datetime
    approver_id: uuid.UUID | None = None
    approver_name: str | None = None
    decision_notes: str | None = None
    decided_at: datetime.datetime | None = None
    restored_days: float | None = None
    restored_detail: str | None = None
    can_decide: bool = False


def _group(db: Session, leave: models.LeaveRequest, lock: bool = False) -> list[models.LeaveRequest]:
    """The leave and every auto-split leg sharing its group id."""
    if leave.linked_leave_request_id is None:
        return [leave]
    gid = leave.linked_leave_request_id
    q = select(models.LeaveRequest).where(
        (models.LeaveRequest.linked_leave_request_id == gid) | (models.LeaveRequest.id == gid)
    ).order_by(models.LeaveRequest.id)
    if lock:
        q = q.with_for_update()
    rows = list(db.scalars(q).all())
    return rows or [leave]


def _approval_started(db: Session, leave: models.LeaveRequest) -> bool:
    """Has anyone approved any step of this leave yet? (approved / L1, or a
    recorded approve action in the tenant's configured multi-step chain)."""
    if leave.status in ("approved", "l1_approved"):
        return True
    return db.scalar(
        select(func.count()).select_from(models.ApprovalAction)
        .join(models.ApprovalRequest, models.ApprovalRequest.id == models.ApprovalAction.request_id)
        .where(models.ApprovalRequest.doctype == "leave_request", models.ApprovalRequest.document_id == leave.id,
               models.ApprovalAction.action.in_(("approve", "approved")))) > 0


def _leave_fields(db: Session, w: models.LeaveWithdrawal) -> dict:
    leave = db.get(models.LeaveRequest, w.leave_request_id)
    group = _group(db, leave) if leave else []
    days = sum(float(lr.days) for lr in group)
    return dict(
        leave_type=" + ".join(lr.leave_type.name for lr in group if lr.leave_type) or "—",
        start_date=crud._fmt_req_date(min(lr.from_date for lr in group)) if group else "—",
        end_date=crud._fmt_req_date(max(lr.to_date for lr in group)) if group else "—",
        number_of_days=f"{days:g}",
    )


def _manager_ids(employee: models.Employee) -> list[uuid.UUID]:
    """The employee's configured reporting manager(s) -- whatever their role."""
    return [i for i in dict.fromkeys((employee.reporting_manager_id, employee.dotted_line_manager_id)) if i]


def _first_approver_ids(db: Session, w: models.LeaveWithdrawal, employee: models.Employee) -> list[uuid.UUID]:
    """Who is asked first: under a configured chain (Administration >
    Approval Workflows) only the current step's approver(s); otherwise the
    reporting manager(s), as before."""
    if not crud._has_custom_approval_workflow(db, w.company_id, DOCTYPE):
        return _manager_ids(employee)
    from .. import approval_engine
    request = crud._get_or_start_approval_request(db, w.company_id, DOCTYPE, w.id, employee.id)
    ids = approval_engine.current_step_approver_employee_ids(db, request, employee)
    return sorted(ids, key=str) or _manager_ids(employee)


def _notify_requested(db: Session, w: models.LeaveWithdrawal, employee: models.Employee) -> None:
    """Withdrawal raised -> reporting manager(s): in-app + leave-style email;
    the configured HR inbox(es) get the email too (as for Leave Apply)."""
    from .. import email_service
    from ..config import settings
    name = crud.employee_display_name(db, employee.id)
    f = _leave_fields(db, w)
    email_on = notification_settings.channel_enabled(db, w.company_id, "leave_withdrawal", "email")
    for mid in _first_approver_ids(db, w, employee):
        crud.create_notification(db, w.company_id, crud.get_user_id_for_employee(db, mid),
                                 f"Leave Withdrawal request from {name}",
                                 f"{name} asked to withdraw {f['leave_type']} ({f['start_date']} – {f['end_date']}, "
                                 f"{f['number_of_days']} day(s))." + (f" Reason: {w.reason}" if w.reason else ""),
                                 entity_type=DOCTYPE, entity_id=w.id, event_key="leave_withdrawal")
        if not email_on:
            continue
        m = db.get(models.Employee, mid)
        email_service.send_leave_withdrawal_email(
            db, to=m.work_email if m else None, kind="requested", employee_name=name,
            employee_code=employee.employee_code, reason=w.reason, status="Pending Approval", decided_by=None,
            restored=None, notes=None, withdrawal_id=w.id, company_id=w.company_id, from_display_name=name, **f)
    if settings.email_hr_recipients and email_on:
        email_service.send_leave_withdrawal_email(
            db, to=settings.email_hr_recipients, kind="requested", employee_name=name,
            employee_code=employee.employee_code, reason=w.reason, status="Pending Approval", decided_by=None,
            restored=None, notes=None, withdrawal_id=w.id, company_id=w.company_id, from_display_name=name, **f)


def _notify_decided(db: Session, w: models.LeaveWithdrawal, employee: models.Employee, decider: str | None,
                    decider_employee_id: uuid.UUID | None) -> None:
    """Decided (or withdrawn without approval) -> the employee (in-app +
    Approved / Rejected leave email) and the reporting manager(s) other than
    the decider (in-app + notice email)."""
    from .. import email_service
    name = crud.employee_display_name(db, employee.id)
    f = _leave_fields(db, w)
    status = "Approved" if w.status == "approved" else "Rejected"
    restored = (f"{float(w.restored_days):g} day(s)" if w.restored_days else "—") if w.status == "approved" else "—"
    auto = w.approver_id is None and w.status == "approved"
    title = ("Leave withdrawn" if auto else f"Leave Withdrawal {w.status}")
    emp_user = crud.get_user_id_for_employee(db, employee.id)
    email_on = notification_settings.channel_enabled(db, w.company_id, "leave_withdrawal", "email")
    crud.create_notification(
        db, w.company_id, emp_user, title,
        (f"Your {f['leave_type']} ({f['start_date']} – {f['end_date']}) was withdrawn. {w.decision_notes} {w.restored_detail or ''}".strip()
         if auto and w.decision_notes == leave_policy.AUTO_APPROVE_NOTE else
         f"Your {f['leave_type']} ({f['start_date']} – {f['end_date']}) was withdrawn — it hadn't been approved yet, so no approval was needed."
         if auto else f"{decider} {w.status} your withdrawal of {f['leave_type']} ({f['start_date']} – {f['end_date']})."
         + (f" {w.restored_detail}." if w.status == "approved" and w.restored_detail else "")),
        entity_type=DOCTYPE, entity_id=w.id, event_key="leave_withdrawal")
    if email_on:
        email_service.send_leave_withdrawal_email(
            db, to=employee.work_email, kind="approved" if w.status == "approved" else "rejected", employee_name=name,
            employee_code=employee.employee_code, reason=w.reason, status=status,
            decided_by=decider or "No approval needed", restored=restored, notes=w.decision_notes, withdrawal_id=w.id,
            company_id=w.company_id, from_display_name=decider, **f)
    for mid in _manager_ids(employee):
        if mid == decider_employee_id:
            continue
        crud.create_notification(db, w.company_id, crud.get_user_id_for_employee(db, mid), f"{name}: {title}",
                                 f"{name}'s {f['leave_type']} ({f['start_date']} – {f['end_date']}) withdrawal: {status}"
                                 + (f" by {decider}" if decider else " (no approval needed)") + ".",
                                 entity_type=DOCTYPE, entity_id=w.id, event_key="leave_withdrawal")
        if not email_on:
            continue
        m = db.get(models.Employee, mid)
        email_service.send_leave_withdrawal_email(
            db, to=m.work_email if m else None, kind="notice", employee_name=name,
            employee_code=employee.employee_code, reason=w.reason, status=status,
            decided_by=decider or "No approval needed", restored=restored, notes=w.decision_notes,
            withdrawal_id=w.id, company_id=w.company_id, from_display_name=decider, **f)


def _apply_withdrawal(db: Session, w: models.LeaveWithdrawal, group: list[models.LeaveRequest],
                      actor: models.User) -> None:
    """Approved withdrawal: every live leg becomes 'withdrawn'; approved
    legs give their days back to the balance (exactly once)."""
    from .. import approval_engine
    restored, parts = 0.0, []
    for lr in group:
        before = lr.status
        if before in ("withdrawn", "cancelled", "rejected"):
            continue
        if before == "approved":
            crud.adjust_leave_allocation_used(db, lr.employee_id, lr.leave_type_id, -float(lr.days),
                                              on_date=lr.from_date)
            restored += float(lr.days)
            parts.append(f"{float(lr.days):g} day(s) {lr.leave_type.name if lr.leave_type else ''}".strip())
        else:
            # Not yet fully approved: close its open approval, nothing to restore.
            approval_engine.close_request(db, lr.company_id, "leave_request", lr.id, actor,
                                          status="cancelled", comments="Withdrawn by employee")
        lr.status = "withdrawn"
        crud.create_audit_log(db, lr.company_id, actor.id, "withdraw", "leave_request", lr.id,
                              changes={"before": before, "after": "withdrawn", "withdrawal_id": str(w.id)})
        attendance_rules.recheck_absences(db, lr.company_id, lr.employee_id, lr.from_date, lr.to_date)
    w.restored_days = restored
    w.restored_detail = ", ".join(parts) + " restored to the balance" if parts else "No balance to restore (leave wasn't approved yet)"


def _can_decide(db: Session, user: models.User, w: models.LeaveWithdrawal) -> bool:
    if w.status != "pending" or user.employee_id is None or user.employee_id == w.employee_id:
        return False
    # N-07: outside the reporting chain only an org-wide leave administrator
    # (Owner / Admin on Leave Approval) decides -- a granular leave
    # approve/reject action alone no longer does. Default flow only: in a
    # configured chain only the active step decides.
    if leave_policy.is_leave_admin(db, user) and not crud._has_custom_approval_workflow(db, w.company_id, DOCTYPE):
        return True
    return crud.can_decide_request_configurable(db, user, w.employee_id, DOCTYPE, w.id)


def _prefetch(db: Session, rows: list[models.LeaveWithdrawal]) -> dict:
    """Loads what _out reads per withdrawal for a whole list at once
    (Performance & Scalability Guide s9 -- ~3.3 queries per row before):
    the leaves (+ type), every leg of split leaves, the employees
    (+ department) and all names shown. Returns {"groups": {group id: legs},
    "names": {employee id: name}}; the rows themselves land in the session's
    identity map, so _out's db.get calls cost no query."""
    from sqlalchemy.orm import selectinload

    leave_ids = {w.leave_request_id for w in rows}
    leaves = db.scalars(select(models.LeaveRequest).options(selectinload(models.LeaveRequest.leave_type))
                        .where(models.LeaveRequest.id.in_(leave_ids))).all() if leave_ids else []
    gids = {lr.linked_leave_request_id for lr in leaves if lr.linked_leave_request_id is not None}
    groups: dict = {}
    if gids:
        for lr in db.scalars(select(models.LeaveRequest).options(selectinload(models.LeaveRequest.leave_type))
                             .where((models.LeaveRequest.linked_leave_request_id.in_(gids))
                                    | (models.LeaveRequest.id.in_(gids)))
                             .order_by(models.LeaveRequest.id)).all():
            gid = lr.linked_leave_request_id if lr.linked_leave_request_id is not None else lr.id
            groups.setdefault(gid, []).append(lr)
    emp_ids = {w.employee_id for w in rows}
    emps = db.scalars(select(models.Employee).options(selectinload(models.Employee.department))
                      .where(models.Employee.id.in_(emp_ids))).all() if emp_ids else []
    name_ids = emp_ids | {w.approver_id for w in rows if w.approver_id} \
        | {e.reporting_manager_id for e in emps if e.reporting_manager_id}
    # "keep_alive": strong references -- the session's identity map is weak,
    # so without them _out's db.get calls would query again.
    return {"groups": groups, "names": crud.employee_display_names_bulk(db, name_ids),
            "keep_alive": [*leaves, *emps]}


def _out(db: Session, w: models.LeaveWithdrawal, viewer: models.User | None = None,
         names: dict | None = None, prefetched: dict | None = None) -> LeaveWithdrawalOut:
    leave = db.get(models.LeaveRequest, w.leave_request_id)
    e = db.get(models.Employee, w.employee_id)
    if prefetched is not None:
        names = {**prefetched["names"], **(names or {})}

    def name(i):
        if i is None:
            return None
        return (names or {}).get(i) or crud.employee_display_name(db, i)

    if leave is not None and prefetched is not None and leave.linked_leave_request_id is not None:
        # Same legs, same order (by id) as _group().
        group = prefetched["groups"].get(leave.linked_leave_request_id) or [leave]
    else:
        group = _group(db, leave) if leave else []
    return LeaveWithdrawalOut(
        id=w.id, employee_id=w.employee_id, employee_name=name(w.employee_id) or "—",
        employee_code=e.employee_code if e else None,
        department=e.department.name if e and e.department else None,
        reporting_manager_name=name(e.reporting_manager_id) if e and e.reporting_manager_id else None,
        leave_request_id=w.leave_request_id,
        leave_type=" + ".join(lr.leave_type.name for lr in group if lr.leave_type) or "—",
        from_date=min(lr.from_date for lr in group) if group else w.requested_at.date(),
        to_date=max(lr.to_date for lr in group) if group else w.requested_at.date(),
        days=float(sum(float(lr.days) for lr in group)),
        is_half_day=bool(leave and leave.is_half_day),
        leave_status_before=w.leave_status_before, leave_status_now=leave.status if leave else "—",
        reason=w.reason, status=w.status, requested_at=w.requested_at, approver_id=w.approver_id,
        approver_name=name(w.approver_id), decision_notes=w.decision_notes, decided_at=w.decided_at,
        restored_days=float(w.restored_days) if w.restored_days is not None else None,
        restored_detail=w.restored_detail,
        can_decide=bool(viewer is not None and _can_decide(db, viewer, w)),
    )


@router.post("/leave-requests/{leave_request_id}/withdraw", response_model=LeaveWithdrawalOut, status_code=201)
def request_leave_withdrawal(
    leave_request_id: uuid.UUID,
    payload: LeaveWithdrawalCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """The employee asks to withdraw their own leave. The leave is untouched
    (still blocking attendance if approved) until this is approved."""
    leave = crud.get_leave_request_for_update(db, leave_request_id)
    if leave is None or leave.company_id != current_user.company_id:
        raise HTTPException(status_code=404, detail="Leave request not found")
    if current_user.employee_id is None or current_user.employee_id != leave.employee_id:
        raise HTTPException(status_code=403, detail="You can only withdraw your own leave")
    if leave.status not in WITHDRAWABLE:
        raise HTTPException(status_code=409, detail=f"This leave is {leave.status.replace('_', ' ')} and can't be withdrawn.")
    if leave.status == "approved" and leave.from_date < crud.company_today(db, leave.company_id):
        # Days already taken can't be handed back by the employee (payroll
        # may have run on them) -- HR corrects past leave.
        raise HTTPException(
            status_code=409,
            detail="This leave has already started, so it can't be withdrawn -- ask HR to correct it.",
        )
    group_ids = [lr.id for lr in _group(db, leave)]
    crud._advisory_lock(db, "leave_withdrawal", str(group_ids[0]))
    if db.scalar(select(models.LeaveWithdrawal.id).where(
            models.LeaveWithdrawal.leave_request_id.in_(group_ids),
            models.LeaveWithdrawal.status == "pending").limit(1)) is not None:
        raise HTTPException(status_code=409, detail="A withdrawal for this leave is already waiting for approval.")
    now = datetime.datetime.now(datetime.timezone.utc)
    w = models.LeaveWithdrawal(
        id=uuid.uuid4(), company_id=leave.company_id, employee_id=leave.employee_id,
        leave_request_id=leave.id, leave_status_before=leave.status, reason=(payload.reason or "").strip(),
        status="pending", requested_at=now)
    db.add(w)
    db.flush()
    crud.create_audit_log(db, leave.company_id, current_user.id, "request_withdrawal", "leave_request", leave.id,
                          changes={"withdrawal_id": str(w.id), "leave_status": leave.status})
    if not _approval_started(db, leave):
        # Nobody has approved any step yet: withdrawn at once (as the
        # existing Cancel does) -- no approval needed, nothing to restore.
        from .. import approval_engine
        for lr in _group(db, leave, lock=True):
            if lr.status in ("withdrawn", "cancelled", "rejected", "approved"):
                continue
            before = lr.status
            lr.status = "withdrawn"
            approval_engine.close_request(db, lr.company_id, "leave_request", lr.id, current_user,
                                          status="cancelled", comments="Withdrawn by employee before approval")
            for note in db.scalars(select(models.Notification).where(
                    models.Notification.entity_type == "leave_request", models.Notification.entity_id == lr.id,
                    models.Notification.read_at.is_(None), models.Notification.user_id != current_user.id)):
                note.read_at = now
            crud.create_audit_log(db, lr.company_id, current_user.id, "withdraw", "leave_request", lr.id,
                                  changes={"before": before, "after": "withdrawn", "withdrawal_id": str(w.id)})
            attendance_rules.recheck_absences(db, lr.company_id, lr.employee_id, lr.from_date, lr.to_date)
        w.status, w.decided_at, w.restored_days = "approved", now, 0
        w.restored_detail = "Withdrawn before any approval — no approval needed, nothing to restore"
        db.commit()
        db.refresh(w)
        _notify_decided(db, w, leave.employee, None, None)
        db.commit()
        return _out(db, w, current_user)
    if not leave_policy.has_any_approver(db, leave.company_id, leave.employee, DOCTYPE, w.id):
        # M-08: nobody else could ever decide it -- approved automatically,
        # days restored, 'auto_approve' audit entry.
        from .. import approval_engine
        w.status, w.decided_at = "approved", now
        w.decision_notes = leave_policy.AUTO_APPROVE_NOTE
        _apply_withdrawal(db, w, _group(db, leave, lock=True), current_user)
        approval_engine.close_request(db, w.company_id, DOCTYPE, w.id, current_user,
                                      status="approved", comments=leave_policy.AUTO_APPROVE_NOTE)
        crud.create_audit_log(db, w.company_id, current_user.id, "auto_approve", DOCTYPE, w.id,
                              changes={"leave_request_id": str(leave.id), "restored_days": str(w.restored_days),
                                       "reason": leave_policy.AUTO_APPROVE_NOTE})
        db.commit()
        db.refresh(w)
        _notify_decided(db, w, leave.employee, None, None)
        db.commit()
        return _out(db, w, current_user)
    db.commit()
    db.refresh(w)
    _notify_requested(db, w, leave.employee)
    db.commit()
    return _out(db, w, current_user)


@router.get("/leave-withdrawals", response_model=list[LeaveWithdrawalOut])
def list_leave_withdrawals(
    status: str | None = None,
    limit: int | None = 200,
    offset: int = 0,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    # Server-side slices (Performance & Scalability Guide s1/s2).
    employee_id: uuid.UUID | None = None,
    cursor: str | None = None,
    response: Response = None,
    # One withdrawal by id (a deep link to a row not loaded yet).
    id: uuid.UUID | None = None,
):
    """Withdrawals the caller may see, newest first. Plain defaults: the
    unified Approvals inbox (routers/approval_inbox.py) calls this handler
    directly. A full page carries the next page's keyset cursor in the
    X-Next-Cursor header; no header = last page."""
    if status is not None and status not in ("pending", "approved", "rejected"):
        raise HTTPException(status_code=422, detail="status must be pending, approved or rejected")
    visible = None if leave_policy.is_leave_admin(db, current_user) \
        else crud.get_visible_employee_ids_for_requests(db, current_user, "leave_request")
    LW = models.LeaveWithdrawal
    q = (select(LW)
         .where(LW.company_id == current_user.company_id)
         .order_by(LW.requested_at.desc(), LW.id.desc()))
    if visible is not None:
        q = q.where(LW.employee_id.in_(visible or [uuid.UUID(int=0)]))
    if employee_id is not None:
        # Only narrows the visibility filter above, never widens it.
        q = q.where(LW.employee_id == employee_id)
    if id is not None:
        # Only narrows the visibility filter above, never widens it.
        q = q.where(LW.id == id)
    if status:
        q = q.where(LW.status == status)
    if cursor:
        try:
            key, last_id = crud.decode_cursor(cursor)
            last_at = datetime.datetime.fromisoformat(key)
        except (crud.InvalidCursor, ValueError) as exc:
            raise HTTPException(status_code=400, detail="Invalid pagination cursor") from exc
        q = q.where(sa_tuple(LW.requested_at, LW.id) < sa_tuple(last_at, last_id))
    # A limit from the query string is capped like every list endpoint
    # (deps.MAX_LIST_LIMIT; it used to accept any value). limit=None can only
    # come from a direct call -- the Approvals inbox passes it to get every
    # row -- and keeps meaning "no limit".
    if limit is not None:
        limit = min(max(int(limit), 1), MAX_LIST_LIMIT)
    offset = max(int(offset or 0), 0)
    # Approvals inbox hook (crud.refine_list_query); a no-op otherwise.
    rows = db.scalars(crud.refine_list_query(q.offset(offset).limit(limit), LW)).all()
    if isinstance(response, Response) and limit is not None and rows and len(rows) == limit:
        last = rows[-1]
        response.headers["X-Next-Cursor"] = crud.encode_cursor(last.requested_at.isoformat(), last.id)
        response.headers["Access-Control-Expose-Headers"] = "X-Next-Cursor"
    pre = _prefetch(db, rows)
    return [_out(db, w, current_user, prefetched=pre) for w in rows]


@router.patch("/leave-withdrawals/{withdrawal_id}", response_model=LeaveWithdrawalOut)
def decide_leave_withdrawal(
    withdrawal_id: uuid.UUID,
    payload: LeaveWithdrawalDecision,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Approve -> the leave is withdrawn and its approved days restored once;
    Reject -> the leave stays exactly as it was."""
    w = db.scalar(select(models.LeaveWithdrawal).where(models.LeaveWithdrawal.id == withdrawal_id).with_for_update())
    if w is None or w.company_id != current_user.company_id:
        raise HTTPException(status_code=404, detail="Withdrawal request not found")
    if w.status != "pending":
        raise HTTPException(status_code=409, detail=f"This withdrawal was already {w.status}.")
    if current_user.employee_id is not None and current_user.employee_id == w.employee_id:
        raise HTTPException(status_code=403, detail="You can't approve or reject your own request")
    if not _can_decide(db, current_user, w):
        raise HTTPException(status_code=403, detail="Only this employee's assigned Reporting Manager can act on this request")
    leave = crud.get_leave_request_for_update(db, w.leave_request_id)
    if leave is None:
        raise HTTPException(status_code=404, detail="Leave request not found")
    crud._advisory_lock(db, "leave_request", str(leave.employee_id))
    group = _group(db, leave, lock=True)
    effective = crud.decide_configurable_request(
        db, current_user, w.employee_id, DOCTYPE, w.id, payload.status, payload.decision_notes)
    now = datetime.datetime.now(datetime.timezone.utc)
    if effective == "pending":  # more steps in a configured chain
        db.commit()
        return _out(db, w, current_user)
    w.status, w.approver_id, w.decision_notes, w.decided_at = effective, current_user.employee_id, payload.decision_notes, now
    if effective == "approved":
        _apply_withdrawal(db, w, group, current_user)
    crud.create_audit_log(db, w.company_id, current_user.id, effective, DOCTYPE, w.id,
                          changes={"leave_request_id": str(w.leave_request_id), "restored_days": str(w.restored_days)})
    db.commit()
    db.refresh(w)
    _notify_decided(db, w, db.get(models.Employee, w.employee_id),
                    crud.employee_display_name(db, current_user.employee_id) if current_user.employee_id else current_user.email,
                    current_user.employee_id)
    db.commit()
    return _out(db, w, current_user)


@router.get("/reports/leave-withdrawals")
def leave_withdrawal_report(
    from_date: datetime.date | None = Query(default=None),
    to_date: datetime.date | None = Query(default=None),
    status: str | None = Query(default=None, pattern="^(pending|approved|rejected)$"),
    employee_id: list[uuid.UUID] | None = Query(default=None),
    manager_id: list[uuid.UUID] | None = Query(default=None),
    leave_type_id: uuid.UUID | None = Query(default=None),
    # Rows returned for the screen (newest first); the totals always cover
    # every match. The CSV / PDF export asks for up to REPORT_EXPORT_ROW_LIMIT.
    row_limit: int = Query(default=REPORT_SCREEN_ROW_LIMIT, ge=1, le=REPORT_EXPORT_ROW_LIMIT),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    access: crud.ReportAccess = Depends(require_report("leave-withdrawals")),
):
    """Reports & Analytics > Leave Withdrawals: every withdrawal request
    (the full history -- one leave can have several) whose leave dates or
    request date fall in the period, with filters."""
    row_limit = plain_param(row_limit, REPORT_SCREEN_ROW_LIMIT)
    visible = crud.get_visible_employee_ids_for_requests(db, current_user, "leave_request")
    # Reports access (crud.report_access): never more than the caller's
    # report scope either.
    visible = crud.within_report_scope(visible, access)
    q = (select(models.LeaveWithdrawal, models.LeaveRequest, models.Employee)
         .join(models.LeaveRequest, models.LeaveRequest.id == models.LeaveWithdrawal.leave_request_id)
         .join(models.Employee, models.Employee.id == models.LeaveWithdrawal.employee_id)
         .where(models.LeaveWithdrawal.company_id == current_user.company_id)
         .order_by(models.LeaveWithdrawal.requested_at.desc(), models.LeaveWithdrawal.id))
    if visible is not None:
        q = q.where(models.LeaveWithdrawal.employee_id.in_(visible or [uuid.UUID(int=0)]))
    if from_date:
        q = q.where(models.LeaveRequest.to_date >= from_date)
    if to_date:
        q = q.where(models.LeaveRequest.from_date <= to_date)
    if status:
        q = q.where(models.LeaveWithdrawal.status == status)
    if employee_id:
        q = q.where(models.LeaveWithdrawal.employee_id.in_(employee_id))
    if manager_id:
        q = q.where(or_(models.Employee.reporting_manager_id.in_(manager_id),
                        models.Employee.dotted_line_manager_id.in_(manager_id)))
    if leave_type_id:
        q = q.where(models.LeaveRequest.leave_type_id == leave_type_id)
    # Totals over EVERY matching withdrawal (one aggregate query) -- they
    # used to be counted from the capped row list.
    by_status = {
        st: (n, restored)
        for st, n, restored in db.execute(
            q.with_only_columns(
                models.LeaveWithdrawal.status, func.count(),
                func.coalesce(func.sum(models.LeaveWithdrawal.restored_days), 0),
            ).order_by(None).group_by(models.LeaveWithdrawal.status)
        ).all()
    }
    rows = db.execute(q.limit(row_limit + 1)).all()
    truncated = len(rows) > row_limit
    rows = rows[:row_limit]
    names = crud.employee_display_names_bulk(db, {w.employee_id for w, _l, _e in rows}
                                             | {w.approver_id for w, _l, _e in rows if w.approver_id}
                                             | {e.reporting_manager_id for _w, _l, e in rows if e.reporting_manager_id})
    pre = _prefetch(db, [w for w, _l, _e in rows])
    out = [_out(db, w, None, names, prefetched=pre) for w, _l, _e in rows]
    # Attempts per leave within the same filters, counted in SQL so a leave
    # whose older attempts fall past the row cap still shows the right number.
    page_leave_ids = {w.leave_request_id for w, _l, _e in rows}
    history = {
        str(lid): n
        for lid, n in db.execute(
            q.where(models.LeaveWithdrawal.leave_request_id.in_(page_leave_ids or [uuid.UUID(int=0)]))
            .with_only_columns(models.LeaveWithdrawal.leave_request_id, func.count())
            .order_by(None).group_by(models.LeaveWithdrawal.leave_request_id)
        ).all()
    }

    def _count(st: str) -> int:
        return int(by_status.get(st, (0, 0))[0])

    # Restored balance is only ever recorded on approved withdrawals (same
    # figure the old per-row sum gave).
    restored = sum(float(r) for _n, r in by_status.values())
    return {
        "rows": [{**x.model_dump(mode="json"), "attempt_count": history.get(str(x.leave_request_id), 1)} for x in out],
        "total": sum(int(n) for n, _r in by_status.values()),
        "pending": _count("pending"),
        "approved": _count("approved"),
        "rejected": _count("rejected"),
        "restored_days": round(restored, 1),
        "truncated": truncated,
        "row_limit": row_limit,
    }
