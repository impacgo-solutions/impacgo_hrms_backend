"""Administration of Freelancer deactivation / re-activation (see app/freelancer_offboarding.py)."""

from __future__ import annotations

import datetime
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import freelancer_offboarding as fo
from .. import models
from ..database import get_db
from ..deps import require_people_access

router = APIRouter(prefix="/api/freelancers", tags=["freelancer-offboarding"])


class DeactivateIn(BaseModel):
    reason: str = Field(min_length=1, max_length=30)
    note: str | None = Field(default=None, max_length=1000)
    end_date: datetime.date | None = None


class ReactivateIn(BaseModel):
    note: str | None = Field(default=None, max_length=1000)


def _employee(db: Session, user: models.User, employee_id: uuid.UUID) -> models.Employee:
    e = db.get(models.Employee, employee_id)
    if e is None or e.company_id != user.company_id:
        raise HTTPException(status_code=404, detail="Employee not found")
    return e


def _raise(exc: fo.OffboardingError):
    raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.get("/offboarding-reasons")
def offboarding_reasons(_: models.User = Depends(require_people_access("view"))):
    return [{"key": k, "label": v} for k, v in fo.REASONS.items()]


@router.get("/inactive")
def inactive_freelancers(
    q: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_people_access("edit")),
):
    """Deactivated Freelancers (kept in the database, hidden from the regular lists)."""
    rows = fo.inactive_freelancers(db, current_user.company_id, q)
    return {"total": len(rows), "items": rows[offset:offset + limit]}


@router.get("/{employee_id}/offboarding-check")
def offboarding_check(
    employee_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_people_access("edit")),
):
    """What this Freelancer still has open -- for the deactivate dialog."""
    e = _employee(db, current_user, employee_id)
    return {"is_freelancer": fo.crud.is_freelancer(e), "is_active": bool(e.is_active), "open_items": fo.open_items(db, e)}


@router.post("/{employee_id}/deactivate", status_code=200)
def deactivate_freelancer(
    employee_id: uuid.UUID,
    payload: DeactivateIn,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_people_access("edit")),
):
    e = _employee(db, current_user, employee_id)
    try:
        ev = fo.deactivate(db, e, current_user, payload.reason, payload.note, payload.end_date)
    except fo.OffboardingError as exc:
        db.rollback()
        _raise(exc)
    db.commit()
    return {"employee_id": e.id, "status": e.status, "is_active": e.is_active, "open_items": ev.open_items}


@router.post("/{employee_id}/reactivate", status_code=200)
def reactivate_freelancer(
    employee_id: uuid.UUID,
    payload: ReactivateIn,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_people_access("edit")),
):
    e = _employee(db, current_user, employee_id)
    try:
        fo.reactivate(db, e, current_user, payload.note)
    except fo.OffboardingError as exc:
        db.rollback()
        _raise(exc)
    db.commit()
    return {"employee_id": e.id, "status": e.status, "is_active": e.is_active}


@router.get("/{employee_id}/offboarding-history")
def offboarding_history(
    employee_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_people_access("edit")),
):
    e = _employee(db, current_user, employee_id)
    return fo.history(db, e.id)
