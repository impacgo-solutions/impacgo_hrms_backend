"""Disable / re-enable a user's Keycloak account and end their Keycloak sessions (Phase 3 soft delete of users).

Copy of ops/soft_delete_users/keycloak_users.py, SYNC flavour only (HRMS is synchronous; the async twins used by IR-Retail are
left out). Functions: disable_keycloak_user / enable_keycloak_user / logout_sessions / keycloak_sub_for.

A user is NEVER deleted from Keycloak: soft delete = enabled=false + sessions ended; restore = enabled=true. The Keycloak id (sub)
comes from public.portal_identities (user_id -> keycloak_sub), which is kept for a soft-deleted user.

Same configuration and error style as keycloak_sync.py: KEYCLOAK_ISSUER (https://host/realms/<realm>), KEYCLOAK_ADMIN_CLIENT_ID,
KEYCLOAK_ADMIN_CLIENT_SECRET from the process environment or backend/.env (or PORTAL_ prefixed). The service account needs the
realm-management roles manage-users + view-users. Not set -> the call is skipped, an ERROR is logged and False is returned (a
missing setting is visible, not silent). Secrets are never logged.

Return values: True = Keycloak now matches the request (already disabled / enabled counts as True); False = skipped (not configured,
no sub, or the Keycloak user does not exist: logged). A failure that must stop the caller raises KeycloakUsersError (its .message
is safe to show the admin): Keycloak unreachable, admin sign-in failed, or an unexpected status.

Usage (contract in CONTRACT.md): inside the delete request, after the soft-delete UPDATEs and before the commit:
    sub = keycloak_users.keycloak_sub_for(db, user_id)        # None when the user has no Keycloak link
    keycloak_users.disable_keycloak_user(sub)                  # raises KeycloakUsersError -> caller rolls back, answers 502
    keycloak_users.logout_sessions(sub)                        # best effort: never raises, False when it did not work
"""
import logging
import os
import threading
import time
from pathlib import Path
from urllib.parse import quote

import httpx

log = logging.getLogger("keycloak_users")
_TIMEOUT = httpx.Timeout(8.0, connect=4.0)
_lock = threading.Lock()
_tok: dict = {"v": None, "exp": 0.0}      # sync token cache

_SUB_SQL = "SELECT keycloak_sub FROM public.portal_identities WHERE user_id = {p}"


class KeycloakUsersError(Exception):
    """`message` is safe to show to the admin who deleted / restored the user."""

    def __init__(self, message: str = "Could not update the user in Keycloak"):
        super().__init__(message)
        self.message = message


# ---- configuration (same as keycloak_sync.py) -------------------------------------------------------------------------
def _dotenv(name: str) -> str:
    here = Path(__file__).resolve().parent
    for p in (Path.cwd() / ".env", here / ".env", here.parent / ".env"):
        try:
            for line in p.read_text(encoding="utf-8-sig").splitlines():
                k, sep, v = line.strip().partition("=")
                if sep and k.strip() == name:
                    return v.strip().strip('"').strip("'")
        except OSError:
            continue
    return ""


def _get(name: str) -> str:
    return (os.environ.get(name) or _dotenv(name) or os.environ.get("PORTAL_" + name) or "").strip()


def _cfg():
    issuer, cid, sec = _get("KEYCLOAK_ISSUER").rstrip("/"), _get("KEYCLOAK_ADMIN_CLIENT_ID"), _get("KEYCLOAK_ADMIN_CLIENT_SECRET")
    if not (issuer and cid and sec):
        return None
    base, sep, realm = issuer.rpartition("/realms/")
    return (base if sep else issuer), (realm if sep else "master"), cid, sec


def _not_configured(what: str, sub) -> None:
    log.error("keycloak_users: KEYCLOAK_ISSUER / KEYCLOAK_ADMIN_CLIENT_ID / KEYCLOAK_ADMIN_CLIENT_SECRET not set - "
              "Keycloak user %s was NOT %s", sub, what)


def _token_url(c) -> str:
    return f"{c[0]}/realms/{quote(c[1], safe='')}/protocol/openid-connect/token"


def _url(c, path: str) -> str:
    return f"{c[0]}/admin/realms/{quote(c[1], safe='')}{path}"


def _uid(sub) -> str:
    return quote(str(sub), safe="")


# ---- sync flavour -----------------------------------------------------------------------------------------------------
def _token(c, http: httpx.Client, force: bool = False) -> str:
    with _lock:
        if not force and _tok["v"] and time.time() < _tok["exp"] - 30:
            return _tok["v"]
        r = http.post(_token_url(c), data={"grant_type": "client_credentials"}, auth=(c[2], c[3]))
        if r.status_code != 200:
            log.error("keycloak admin token endpoint returned %s", r.status_code)
            raise KeycloakUsersError("Keycloak admin sign-in failed")
        b = r.json()
        _tok["v"], _tok["exp"] = b["access_token"], time.time() + float(b.get("expires_in", 60))
        return _tok["v"]


def _call(c, http, method, path, **kw) -> httpx.Response:
    for attempt in (0, 1):
        r = http.request(method, _url(c, path), headers={"Authorization": f"Bearer {_token(c, http, attempt == 1)}"}, **kw)
        if r.status_code != 401 or attempt:
            return r
    return r


def _set_enabled(sub, enabled: bool) -> bool:
    what = "enabled" if enabled else "disabled"
    if not sub:
        log.info("keycloak_users: no Keycloak link for this user, nothing to %s", "enable" if enabled else "disable")
        return False
    c = _cfg()
    if c is None:
        _not_configured(what, sub)
        return False
    try:
        with httpx.Client(timeout=_TIMEOUT) as http:
            r = _call(c, http, "GET", f"/users/{_uid(sub)}")
            if r.status_code == 404:
                log.error("keycloak_users: Keycloak user %s does not exist; NOT %s", sub, what)
                return False
            if r.status_code != 200:
                log.error("keycloak_users: get user -> %s", r.status_code)
                raise KeycloakUsersError()
            rep = r.json()
            if bool(rep.get("enabled")) == enabled:
                return True
            rep["enabled"] = enabled  # full representation back: a partial PUT is refused when Keycloak's user profile has required attributes
            r = _call(c, http, "PUT", f"/users/{_uid(sub)}", json=rep)
            if r.status_code not in (200, 204):
                log.error("keycloak_users: set enabled=%s -> %s", enabled, r.status_code)
                raise KeycloakUsersError()
            return True
    except KeycloakUsersError:
        raise
    except httpx.HTTPError as e:
        log.error("keycloak_users: Keycloak unreachable (%s)", type(e).__name__)
        raise KeycloakUsersError("Keycloak is not reachable") from None


def disable_keycloak_user(keycloak_sub) -> bool:
    """PUT users/{id} enabled=false. True when the account is disabled afterwards; False when skipped; raises KeycloakUsersError on failure."""
    return _set_enabled(keycloak_sub, False)


def enable_keycloak_user(keycloak_sub) -> bool:
    """PUT users/{id} enabled=true (restore). Same return / error rules as disable_keycloak_user."""
    return _set_enabled(keycloak_sub, True)


def logout_sessions(keycloak_sub) -> bool:
    """POST users/{id}/logout: ends every Keycloak session of the user. BEST EFFORT: never raises (a disabled account cannot refresh
    its tokens anyway; the app sessions are ended by token_version / portal_sessions). True = done, False = skipped or failed (logged)."""
    if not keycloak_sub:
        return False
    c = _cfg()
    if c is None:
        _not_configured("logged out", keycloak_sub)
        return False
    try:
        with httpx.Client(timeout=_TIMEOUT) as http:
            r = _call(c, http, "POST", f"/users/{_uid(keycloak_sub)}/logout")
            if r.status_code in (200, 204):
                return True
            log.error("keycloak_users: logout sessions -> %s", r.status_code)
    except Exception as e:  # noqa: BLE001 - best effort by design
        log.error("keycloak_users: logout sessions failed (%s)", type(e).__name__)
    return False


def keycloak_sub_for(db, user_id) -> str | None:
    """The Keycloak id linked to public.users.id `user_id`, or None. `db` = SQLAlchemy Session / Connection."""
    from sqlalchemy import text
    row = db.execute(text(_SUB_SQL.format(p=":u")), {"u": user_id}).first()
    return str(row[0]) if row and row[0] else None
