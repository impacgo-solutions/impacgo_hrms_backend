"""Soft delete / restore / list of USERS (Phase 3, ops/soft_delete_users/CONTRACT.md).

A login lives in up to three tables: public.users (U), <tenant>.core_users (same id, or the row with the same
employee_id) and public.admin_users (id = U). Delete and restore act on ALL of them in ONE transaction:

  delete : mark deleted_at/deleted_by/delete_reason/purge_after, is_active=false / status='inactive', token_version+1,
           revoke portal_sessions, drop the cached auth state + close sockets, disable the Keycloak account (a Keycloak
           failure rolls everything back: 502, nothing changed), audit `user_soft_delete`.
  restore: 409 email_in_use when a live row holds the email, clear the markers, is_active=true / status='active' (D2),
           token_version+1, enable the Keycloak account, audit `user_restore`.
  list   : deleted users of the caller's company, newest delete first (never password_hash).

portal_identities / portal_user_access / portal_user_roles are kept (restore needs them; only the purge job removes them).
Reading deleted rows needs `include_deleted=True` (soft_delete.py hook) or raw SQL, which is what this module does.
"""

from __future__ import annotations

import logging
import uuid

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import auth_state, crud, keycloak_users, models, role_tiers, ws_manager

logger = logging.getLogger("user_soft_delete")


def _has_table(db: Session, name: str) -> bool:
    return db.execute(text("SELECT to_regclass(:n)"), {"n": name}).scalar() is not None


def _public_id(db: Session, core: models.User, deleted: bool) -> uuid.UUID | None:
    """public.users.id behind a core_users row (same id, else the row with the same employee_id)."""
    row = db.execute(
        text(
            "SELECT id FROM public.users WHERE (id = :uid OR (employee_id = :eid AND :eid IS NOT NULL)) "
            f"AND deleted_at IS {'NOT NULL' if deleted else 'NULL'} ORDER BY (id = :uid) DESC LIMIT 1"
        ),
        {"uid": core.id, "eid": core.employee_id},
    ).first()
    return row.id if row is not None else None


def _keycloak_sub(db: Session, public_id: uuid.UUID | None) -> str | None:
    if public_id is None or not _has_table(db, "public.portal_identities"):
        return None
    return keycloak_users.keycloak_sub_for(db, public_id)


def _actor_public_id(db: Session, actor: models.User) -> uuid.UUID:
    return auth_state.public_user_id_for_core_user(db, actor) or actor.id


def _find_core(db: Session, user_id: uuid.UUID, company_id: uuid.UUID, deleted: bool) -> models.User | None:
    q = select(models.User).where(
        models.User.id == user_id,
        models.User.deleted_at.is_not(None) if deleted else models.User.deleted_at.is_(None),
    ).execution_options(include_deleted=True)
    core = db.scalar(q)
    if core is None or core.company_id != company_id:
        return None
    return core


def _live_active_owner_count(db: Session, company_id: uuid.UUID) -> int:
    return int(db.execute(
        text(
            "SELECT count(DISTINCT c.id) FROM core_users c "
            "JOIN core_user_roles ur ON ur.user_id = c.id JOIN core_roles r ON r.id = ur.role_id "
            "WHERE r.name = :owner AND c.company_id = :cid AND c.status = 'active' AND c.deleted_at IS NULL"
        ),
        {"owner": role_tiers.OWNER_ROLE_NAME, "cid": company_id},
    ).scalar() or 0)


def soft_delete_user(db: Session, actor: models.User, user_id: uuid.UUID, reason: str | None) -> dict:
    core = _find_core(db, user_id, actor.company_id, deleted=False)
    if core is None:
        if _find_core(db, user_id, actor.company_id, deleted=True) is not None:
            raise HTTPException(status_code=409, detail="User is already deleted")
        raise HTTPException(status_code=404, detail="User not found")
    if core.id == actor.id:
        raise HTTPException(status_code=400, detail="You can't delete your own account")
    error = role_tiers.user_management_error(db, actor, core)
    if error is not None:
        raise HTTPException(status_code=403, detail=error)
    if role_tiers.is_owner(db, core.id) and _live_active_owner_count(db, core.company_id) <= 1:
        raise HTTPException(status_code=409, detail="You can't delete the last active Organization Owner")

    why = (reason or "").strip()[:500] or None
    public_id = _public_id(db, core, deleted=False)
    actor_id = _actor_public_id(db, actor)
    params = {"actor": actor_id, "why": why}

    deleted_at = None
    purge_after = None
    if public_id is not None:
        tv = ", token_version = coalesce(token_version, 0) + 1" if auth_state.has_token_version(db) else ""
        row = db.execute(
            text(
                "UPDATE public.users SET deleted_at = now(), deleted_by = :actor, delete_reason = :why, "
                f"purge_after = now() + interval '3 years', is_active = false{tv} "
                "WHERE id = :pid AND deleted_at IS NULL RETURNING deleted_at, purge_after"
            ),
            {**params, "pid": public_id},
        ).first()
        if row is not None:
            deleted_at, purge_after = row.deleted_at, row.purge_after
        db.execute(
            text(
                "UPDATE public.admin_users SET deleted_at = now(), deleted_by = :actor, delete_reason = :why, "
                "purge_after = now() + interval '3 years', is_active = false WHERE id = :pid AND deleted_at IS NULL"
            ),
            {**params, "pid": public_id},
        )
    row = db.execute(
        text(
            "UPDATE core_users SET deleted_at = now(), deleted_by = :actor, delete_reason = :why, "
            "purge_after = now() + interval '3 years', status = 'inactive', updated_at = now() "
            "WHERE (id = :cid OR (employee_id = :eid AND :eid IS NOT NULL)) AND deleted_at IS NULL "
            "RETURNING deleted_at, purge_after"
        ),
        {**params, "cid": core.id, "eid": core.employee_id},
    ).first()
    if deleted_at is None and row is not None:
        deleted_at, purge_after = row.deleted_at, row.purge_after

    if _has_table(db, "public.portal_sessions") and public_id is not None:
        db.execute(
            text("UPDATE public.portal_sessions SET revoked_at = now() WHERE user_id = :u AND revoked_at IS NULL"),
            {"u": public_id},
        )

    sub = _keycloak_sub(db, public_id)
    try:
        kc_done = keycloak_users.disable_keycloak_user(sub)
    except keycloak_users.KeycloakUsersError as exc:
        db.rollback()
        auth_state.invalidate(public_id)
        raise HTTPException(status_code=502, detail=f"{exc.message}. Nothing was changed.") from None

    crud.create_audit_log(
        db, core.company_id, actor.id, "user_soft_delete", "user", core.id,
        changes={"reason": why} if why else None,
    )
    try:
        db.commit()
    except Exception:
        db.rollback()
        if kc_done:
            try:
                keycloak_users.enable_keycloak_user(sub)
            except Exception as exc:  # noqa: BLE001
                logger.error("user %s: commit failed and Keycloak re-enable failed (%s)", core.id, type(exc).__name__)
        raise
    auth_state.invalidate(public_id)
    ws_manager.queue_close(db, core.id)
    keycloak_users.logout_sessions(sub)
    return {
        "ok": True,
        "deleted_at": deleted_at.isoformat() if deleted_at else None,
        "purge_after": purge_after.isoformat() if purge_after else None,
        "keycloak": "disabled" if kc_done else "skipped",
    }


def _email_in_use(db: Session, emails: set[str], core_id: uuid.UUID) -> bool:
    for email in emails:
        found = db.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM public.users WHERE lower(email) = :e AND deleted_at IS NULL) "
                "OR EXISTS (SELECT 1 FROM core_users WHERE lower(email) = :e AND deleted_at IS NULL AND id <> :cid) "
                "OR EXISTS (SELECT 1 FROM public.admin_users WHERE lower(email) = :e AND deleted_at IS NULL)"
            ),
            {"e": email, "cid": core_id},
        ).scalar()
        if found:
            return True
    return False


def _email_in_use_error() -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={"code": "email_in_use", "message": "A live user already uses this email; the deleted user can't be restored"},
    )


def restore_user(db: Session, actor: models.User, user_id: uuid.UUID) -> dict:
    core = _find_core(db, user_id, actor.company_id, deleted=True)
    if core is None:
        raise HTTPException(status_code=404, detail="Deleted user not found")
    public_id = _public_id(db, core, deleted=True)

    emails = {(core.email or "").strip().lower()}
    if public_id is not None:
        for tbl in ("public.users", "public.admin_users"):
            e = db.execute(text(f"SELECT email FROM {tbl} WHERE id = :p"), {"p": public_id}).scalar()
            if e:
                emails.add(e.strip().lower())
    emails.discard("")
    if _email_in_use(db, emails, core.id):
        raise _email_in_use_error()

    clear = "deleted_at = NULL, deleted_by = NULL, delete_reason = NULL, purge_after = NULL"
    try:
        if public_id is not None:
            tv = ", token_version = coalesce(token_version, 0) + 1" if auth_state.has_token_version(db) else ""
            db.execute(
                text(f"UPDATE public.users SET {clear}, is_active = true{tv} WHERE id = :p AND deleted_at IS NOT NULL"),
                {"p": public_id},
            )
            db.execute(
                text(f"UPDATE public.admin_users SET {clear}, is_active = true WHERE id = :p AND deleted_at IS NOT NULL"),
                {"p": public_id},
            )
        db.execute(
            text(
                f"UPDATE core_users SET {clear}, status = 'active', updated_at = now() "
                "WHERE (id = :cid OR (employee_id = :eid AND :eid IS NOT NULL)) AND deleted_at IS NOT NULL"
            ),
            {"cid": core.id, "eid": core.employee_id},
        )
        db.flush()
    except IntegrityError:
        db.rollback()
        raise _email_in_use_error() from None

    sub = _keycloak_sub(db, public_id)
    try:
        kc_done = keycloak_users.enable_keycloak_user(sub)
    except keycloak_users.KeycloakUsersError as exc:
        db.rollback()
        raise HTTPException(status_code=502, detail=f"{exc.message}. Nothing was changed.") from None

    crud.create_audit_log(db, core.company_id, actor.id, "user_restore", "user", core.id)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if kc_done:
            try:
                keycloak_users.disable_keycloak_user(sub)
            except Exception as exc:  # noqa: BLE001
                logger.error("user %s: commit failed and Keycloak disable failed (%s)", core.id, type(exc).__name__)
        raise _email_in_use_error() from None
    except Exception:
        db.rollback()
        if kc_done:
            try:
                keycloak_users.disable_keycloak_user(sub)
            except Exception as exc:  # noqa: BLE001
                logger.error("user %s: commit failed and Keycloak disable failed (%s)", core.id, type(exc).__name__)
        raise
    auth_state.invalidate(public_id)
    return {"ok": True, "keycloak": "enabled" if kc_done else "skipped"}


def list_deleted_users(db: Session, company_id: uuid.UUID) -> list[dict]:
    rows = db.execute(
        text(
            "SELECT c.id, c.email, coalesce(c.full_name, p.full_name) AS full_name, "
            "  (SELECT r.name FROM core_user_roles ur JOIN core_roles r ON r.id = ur.role_id "
            "    WHERE ur.user_id = c.id ORDER BY ur.created_at NULLS LAST, ur.role_id LIMIT 1) AS role, "
            "  c.deleted_at, c.deleted_by, "
            "  coalesce(d.full_name, dp.full_name) AS deleted_by_name, c.delete_reason, c.purge_after "
            "FROM core_users c "
            "LEFT JOIN public.users p ON p.id = c.id "
            "LEFT JOIN core_users d ON d.id = c.deleted_by "
            "LEFT JOIN public.users dp ON dp.id = c.deleted_by "
            "WHERE c.company_id = :cid AND c.deleted_at IS NOT NULL ORDER BY c.deleted_at DESC, c.id"
        ),
        {"cid": company_id},
    ).all()
    return [
        {
            "id": str(r.id), "email": r.email, "full_name": r.full_name, "role": r.role,
            "deleted_at": r.deleted_at.isoformat() if r.deleted_at else None,
            "deleted_by": str(r.deleted_by) if r.deleted_by else None,
            "deleted_by_name": r.deleted_by_name, "delete_reason": r.delete_reason,
            "purge_after": r.purge_after.isoformat() if r.purge_after else None,
        }
        for r in rows
    ]
