"""HRMS <-> Keycloak glue: every login an admin creates here is also created in the IMPACGO Keycloak realm (so the person can sign in
through the ERP portal), and Keycloak follows deactivation and admin password resets. The Keycloak client itself is keycloak_provision.py
(vendored unchanged); this file only decides WHEN to call it and what to do when it fails.

  create   provision_user(...)  -- called inside the DB transaction, right after the login rows are written (crud.create_employee).
           Keycloak fails (down / refused / required-but-unconfigured) -> HTTP 502 "...nothing was saved" (the caller rolls the transaction back);
           Keycloak refuses the password -> HTTP 422 with its message. A Keycloak user created in this transaction is DELETED again if the
           transaction does not commit (see the two session listeners at the bottom).
  portal   link_portal(...)     -- public.portal_identities / portal_user_access / portal_user_roles, the same rows the portal's own
           create_user writes, so the new person shows up in the portal for this app (code "hrms").
  disable  queue_enabled(...)   -- best effort, runs after the DB commit; a Keycloak outage never blocks the app's own deactivation.
  reset    reset_password_or_raise(...) -- an ADMIN reset: Keycloak failure -> HTTP 502 and the caller must not change the app password.

Nothing here logs or returns a password.
"""
from __future__ import annotations

import logging
import secrets
import string
from contextlib import contextmanager

from fastapi import HTTPException
from sqlalchemy import event, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from . import keycloak_provision as kp

log = logging.getLogger("keycloak_sync")

PORTAL_APP_CODE = "hrms"
# Placeholder logins (a phone number standing in for an e-mail) never exist in Keycloak.
SYNTHETIC_EMAIL_SUFFIXES = ("@phone.retail.impacgo.com",)

CREATE_FAILED = "Could not create the user in Keycloak, nothing was saved"
RESET_FAILED = "Could not update the password in Keycloak, nothing was changed"

_CREATED = "_kc_created"  # session.info: kc ids created in the open transaction
_ENABLE = "_kc_pending_enabled"  # session.info: (email, enabled) to apply after commit


def get_provisioner() -> kp.Provisioner:
    """Indirection so tests can swap the provisioner."""
    return kp.get_provisioner()


# -- small helpers ---------------------------------------------------------------------------------------------------
def should_skip(email: str | None) -> bool:
    e = (email or "").strip().lower()
    return not e or "@" not in e or e.endswith(SYNTHETIC_EMAIL_SUFFIXES)


def split_name(full_name: str | None) -> tuple[str, str]:
    parts = (full_name or "").strip().split(None, 1)
    return (parts[0], parts[1]) if len(parts) == 2 else ((parts[0], "") if parts else ("", ""))


def generate_password() -> str:
    """A strong random password for a login that was created without one (never shown or logged)."""
    alphabet = string.ascii_letters + string.digits
    return "Kc!" + "".join(secrets.choice(alphabet) for _ in range(20)) + "9a"


def _raise_for(exc: kp.KcError, failed_detail: str):
    if isinstance(exc, kp.KcPasswordPolicy):
        raise HTTPException(status_code=422, detail=exc.message or "The password does not meet Keycloak's password policy") from None
    log.warning("keycloak call failed: %s", exc.reason)
    raise HTTPException(status_code=502, detail=failed_detail) from None


# -- create ----------------------------------------------------------------------------------------------------------
def provision_user(db: Session, *, email: str, first_name: str, last_name: str, password: str, user_id, role_id=None,
                   tenant_slug: str | None = None, actor_id=None) -> kp.KcResult | None:
    """Keycloak user + portal link rows for a login just written to this transaction. Returns None when skipped.
    Raises HTTPException(502/422); the caller rolls back (the Keycloak user, if one was made, is deleted by the session listeners)."""
    if should_skip(email):
        return None
    try:
        result = get_provisioner().ensure_user(email, first_name, last_name, password)
    except kp.KcError as e:
        _raise_for(e, CREATE_FAILED)
    if result is None:  # optional mode and not configured: the app user exists, Keycloak does not (a warning was logged)
        return None
    if result.created:
        db.info.setdefault(_CREATED, []).append(result.kc_id)
    link_portal(db, kc_id=result.kc_id, user_id=user_id, email=email, role_id=role_id, tenant_slug=tenant_slug, assigned_by=actor_id)
    return result


def _missing_table(exc: SQLAlchemyError) -> bool:
    msg = str(getattr(exc, "orig", exc)).lower()
    return "does not exist" in msg or "no such table" in msg or getattr(getattr(exc, "orig", None), "pgcode", None) == "42P01"


def link_portal(db: Session, *, kc_id: str, user_id, email: str, role_id=None, tenant_slug: str | None = None, assigned_by=None) -> None:
    """The three public.portal_* rows the portal's create_user writes (idempotent). A database without these tables (a test DB that never
    had the portal migrations) is tolerated; any other error propagates so the whole creation rolls back."""
    p = {"s": kc_id, "u": str(user_id), "e": email.strip().lower(), "app": PORTAL_APP_CODE,
         "by": str(assigned_by) if assigned_by else None}
    try:
        with db.begin_nested():
            db.execute(text("INSERT INTO public.portal_identities (keycloak_sub, user_id, email_at_link, last_login_at) "
                            "VALUES (:s, CAST(:u AS uuid), :e, now()) ON CONFLICT DO NOTHING"), p)
            db.execute(text("INSERT INTO public.portal_user_access (user_id, apps, updated_by) "
                            "VALUES (CAST(:u AS uuid), ARRAY[CAST(:app AS text)], CAST(:by AS uuid)) "
                            "ON CONFLICT (user_id) DO UPDATE SET apps = array_append(portal_user_access.apps, CAST(:app AS text)), "
                            "updated_at = now() WHERE NOT (CAST(:app AS text) = ANY (portal_user_access.apps))"), p)
            if role_id is not None and tenant_slug:
                db.execute(text("INSERT INTO public.portal_user_roles (user_id, tenant_slug, role_id, assigned_by) "
                                "VALUES (CAST(:u AS uuid), :t, CAST(:r AS uuid), CAST(:by AS uuid)) ON CONFLICT DO NOTHING"),
                           {**p, "t": tenant_slug, "r": str(role_id)})
    except SQLAlchemyError as e:
        if not _missing_table(e):
            raise
        log.warning("portal link rows not written: a public.portal_* table is missing (%s)", type(e).__name__)


# -- compensation ----------------------------------------------------------------------------------------------------
def mark(db: Session) -> int:
    return len(db.info.get(_CREATED, ()))


def compensate_since(db: Session, start: int = 0) -> None:
    """Delete the Keycloak users this session created after position `start` (their DB rows were rolled back)."""
    ids = db.info.get(_CREATED, [])
    doomed, db.info[_CREATED] = ids[start:], ids[:start]
    for kc_id in doomed:
        get_provisioner().delete_user(kc_id)  # never raises


@contextmanager
def undo_on_error(db: Session):
    """`with db.begin_nested(), undo_on_error(db):` -- a failure inside the savepoint also removes the Keycloak users made inside it."""
    start = mark(db)
    try:
        yield
    except BaseException:
        compensate_since(db, start)
        raise


# -- deactivate / activate (best effort, after the commit) ------------------------------------------------------------
def queue_enabled(db: Session, email: str | None, enabled: bool) -> None:
    if not should_skip(email):
        db.info.setdefault(_ENABLE, []).append((email.strip().lower(), bool(enabled)))


def _apply_enabled(items) -> None:
    for email, enabled in items:
        try:
            get_provisioner().set_enabled(email, enabled)
        except Exception as e:  # noqa: BLE001 -- never block the app's own deactivation
            log.error("keycloak set_enabled(%s) failed after the app change was saved (%s); fix it in Keycloak by hand",
                      "on" if enabled else "off", type(e).__name__)


# -- admin password reset --------------------------------------------------------------------------------------------
def reset_password_or_raise(email: str | None, new_password: str, first_name: str = "", last_name: str = "") -> None:
    """Call AFTER the app-side change is staged and BEFORE commit; on HTTPException the caller rolls back so both stay in step."""
    if should_skip(email):
        return
    try:
        get_provisioner().reset_password(email, new_password, first_name, last_name)
    except kp.KcError as e:
        _raise_for(e, RESET_FAILED)


# -- session listeners (registered once, for every Session, like ws_manager) -------------------------------------------
@event.listens_for(Session, "after_commit")
def _after_commit(session: Session) -> None:
    session.info.pop(_CREATED, None)  # committed: the Keycloak users stay
    items = session.info.pop(_ENABLE, None)
    if items:
        _apply_enabled(items)


@event.listens_for(Session, "after_transaction_end")
def _after_transaction_end(session: Session, transaction) -> None:
    if transaction.parent is not None or transaction.nested:
        return  # a savepoint ending changes nothing for Keycloak
    session.info.pop(_ENABLE, None)  # not committed: nothing to apply
    if session.info.get(_CREATED):  # the outermost transaction ended without a commit: take the Keycloak users back
        compensate_since(session, 0)
