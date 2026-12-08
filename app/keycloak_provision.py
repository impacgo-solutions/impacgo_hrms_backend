"""Creates, enables/disables and resets users in the IMPACGO Keycloak realm, so a user an admin creates in ANY app can sign in through the ERP portal.

One file, vendored unchanged into every backend (Retail, HRMS, Make, Finance, Chain). It is the portal's own admin client (app/auth/keycloak_admin.py)
reduced to what user creation needs and made independent of the portal's settings.

Configuration (environment only, never logged or returned):
  KEYCLOAK_ISSUER               https://auth.example.com/realms/<realm>   (the portal's PORTAL_KEYCLOAK_ISSUER is accepted too)
  KEYCLOAK_ADMIN_CLIENT_ID      a service-account client that may only manage users (realm-management: manage-users, view-users)
  KEYCLOAK_ADMIN_CLIENT_SECRET
  KEYCLOAK_PROVISION            "optional" (default): if the three values above are missing, creating a user in the app still works and a warning
                                is logged (the user must then be added to Keycloak by hand). "required": creation is refused when Keycloak cannot be
                                reached or is not configured. "off": never call Keycloak.

Usage (sync; async apps call it through asyncio.to_thread):
    kc = get_provisioner()
    result = kc.ensure_user(email, first, last, password)      # KcResult(kc_id, created) or None when skipped
    ...  # app database work; if it fails AFTER this call and result.created: kc.delete_user(result.kc_id)
    kc.set_enabled(email, False)                                # deactivate
    kc.reset_password(email, new_password, first, last)         # admin password reset (creates the user if it is missing)
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from urllib.parse import quote

import httpx

log = logging.getLogger("keycloak_provision")
TIMEOUT = httpx.Timeout(8.0, connect=4.0)


class KcError(Exception):
    """Generic failure. `reason` is a fixed string for logs, never a response body or secret."""

    def __init__(self, reason: str = "keycloak error"):
        super().__init__(reason)
        self.reason = reason


class KcUnavailable(KcError):
    pass


class KcNotConfigured(KcError):
    pass


class KcPasswordPolicy(KcError):
    """Keycloak refused the password; `message` is its policy text (already scrubbed of the password)."""

    def __init__(self, message: str):
        super().__init__("password policy")
        self.message = message


@dataclass(frozen=True)
class KcResult:
    kc_id: str
    created: bool  # True when this call created the Keycloak user (so a rollback should delete it); False when it already existed


_BAD_NAME_CHARS = re.compile(r'[<>&"$%!#?;*~/\\|^=\[\]{}()]')


def clean_name(value: str | None, fallback: str = "") -> str:
    """Keycloak's default profile rules refuse a first/last name containing any of <>&"$%!#?;*~/ | ^=[]{}() ; a display name such as
    "Etor Store Manager (DC)" would make the whole create fail. Those characters become spaces; an empty result falls back to `fallback`."""
    out = re.sub(r"\s+", " ", _BAD_NAME_CHARS.sub(" ", value or "")).strip()
    return out or fallback


def _error_text(r: httpx.Response) -> str:
    try:
        j = r.json()
        return str(j.get("errorMessage") or j.get("error_description") or j.get("error") or "")[:300]
    except ValueError:
        return ""


class Provisioner:
    def __init__(self, issuer: str, client_id: str, client_secret: str, mode: str = "optional", transport: httpx.BaseTransport | None = None):
        self.mode = (mode or "optional").strip().lower()
        self._client_id, self._secret = client_id.strip(), client_secret
        issuer = issuer.strip().rstrip("/")
        base, sep, realm = issuer.rpartition("/realms/")
        self._base = base if sep else issuer
        self._realm = realm if sep else "master"
        self._http = httpx.Client(transport=transport, timeout=TIMEOUT)
        self._token: str | None = None
        self._token_exp = 0.0
        self._lock = threading.Lock()

    # -- state ------------------------------------------------------------
    @property
    def configured(self) -> bool:
        return bool(self._base and self._client_id and self._secret)

    @property
    def active(self) -> bool:
        """Will this process call Keycloak at all?"""
        return self.mode != "off" and self.configured

    def _skip_or_raise(self, what: str) -> bool:
        """True = skip quietly (optional mode, not configured / off); raises in required mode when Keycloak is not usable."""
        if self.mode == "off":
            return True
        if not self.configured:
            if self.mode == "required":
                raise KcNotConfigured("keycloak is not configured")
            log.warning("keycloak not configured: %s was NOT done in Keycloak (add the user there by hand)", what)
            return True
        return False

    # -- token / http -----------------------------------------------------
    def _token_value(self, force: bool = False) -> str:
        with self._lock:
            if not force and self._token and time.time() < self._token_exp - 30:
                return self._token
            url = f"{self._base}/realms/{quote(self._realm, safe='')}/protocol/openid-connect/token"
            try:
                r = self._http.post(url, data={"grant_type": "client_credentials"}, auth=(self._client_id, self._secret))
            except httpx.HTTPError as e:
                raise KcUnavailable("token request failed") from e
            if r.status_code != 200:
                log.error("keycloak token endpoint returned %s (check KEYCLOAK_ADMIN_CLIENT_ID/SECRET and that Service accounts is ON)", r.status_code)
                raise KcError(f"token endpoint status {r.status_code}")
            try:
                body = r.json()
                tok, ttl = body["access_token"], float(body.get("expires_in", 60))
            except (ValueError, KeyError, TypeError) as e:
                raise KcError("token response invalid") from e
            self._token, self._token_exp = tok, time.time() + ttl
            return tok

    def _request(self, method: str, path: str, *, json=None, params=None, secret: str | None = None) -> httpx.Response:
        url = f"{self._base}/admin/realms/{quote(self._realm, safe='')}{path}"
        for attempt in (0, 1):
            tok = self._token_value(force=attempt == 1)
            try:
                r = self._http.request(method, url, json=json, params=params, headers={"Authorization": f"Bearer {tok}"})
            except httpx.HTTPError as e:
                raise KcUnavailable("request failed") from e
            if r.status_code == 401 and attempt == 0:
                continue
            break
        if r.status_code == 400:
            msg = _error_text(r)
            if secret:
                msg = msg.replace(secret, "***")
            if "password" in msg.lower():
                raise KcPasswordPolicy(msg)
            log.error("keycloak %s %s -> 400: %s", method, path.split("?")[0], msg[:200])
            raise KcError("bad request")
        if r.status_code >= 400:
            log.error("keycloak %s %s -> %s%s", method, path.split("?")[0], r.status_code,
                      " (403 = the client's service account lacks realm-management manage-users/view-users)" if r.status_code == 403 else "")
            raise KcError(f"status {r.status_code}")
        return r

    # -- operations -------------------------------------------------------
    def find_by_email(self, email: str) -> dict | None:
        r = self._request("GET", "/users", params={"email": email, "exact": "true"})
        try:
            rows = r.json()
        except ValueError as e:
            raise KcError("invalid response") from e
        for u in rows if isinstance(rows, list) else []:
            if str(u.get("email", "")).lower() == email.lower() or str(u.get("username", "")).lower() == email.lower():
                return u
        return None

    def ensure_user(self, email: str, first_name: str, last_name: str, password: str, temporary: bool = True) -> KcResult | None:
        """The Keycloak user for this email: created (enabled, e-mail verified, with `password` as a TEMPORARY password so the person sets
        their own at the first sign-in) or, if it already exists, reused untouched. None when skipped (not configured, optional mode)."""
        email = email.strip().lower()
        if self._skip_or_raise("creating the user"):
            return None
        found = self.find_by_email(email)
        if found:
            return KcResult(found["id"], False)
        local = email.split("@")[0]
        first_name, last_name = clean_name(first_name, clean_name(local, "User")), clean_name(last_name)
        body = {"username": email, "email": email, "firstName": first_name, "lastName": last_name or first_name, "enabled": True,
                "emailVerified": True, "credentials": [{"type": "password", "value": password, "temporary": bool(temporary)}]}
        r = self._request("POST", "/users", json=body, secret=password)
        loc = r.headers.get("location", "")
        kc_id = loc.rstrip("/").rsplit("/", 1)[-1] if loc else ""
        if not kc_id:
            kc_id = (self.find_by_email(email) or {}).get("id", "")
        if not kc_id:
            raise KcError("created user id unknown")
        return KcResult(kc_id, True)

    def set_enabled(self, email: str, enabled: bool) -> bool:
        """Switch the Keycloak user on/off. True when done, False when skipped or the user is not in Keycloak."""
        if self._skip_or_raise("enabling/disabling the user"):
            return False
        found = self.find_by_email(email.strip().lower())
        if not found:
            return False
        self._request("PUT", f"/users/{quote(found['id'], safe='')}", json={"enabled": bool(enabled)})
        return True

    def reset_password(self, email: str, password: str, first_name: str = "", last_name: str = "") -> bool:
        """An admin's password reset: Keycloak password set as temporary. Creates the user when it is missing. True when done."""
        email = email.strip().lower()
        if self._skip_or_raise("resetting the password"):
            return False
        found = self.find_by_email(email)
        if not found:
            return self.ensure_user(email, first_name, last_name, password) is not None
        self._request("PUT", f"/users/{quote(found['id'], safe='')}/reset-password", json={"type": "password", "value": password, "temporary": True},
                      secret=password)
        return True

    def delete_user(self, kc_id: str) -> None:
        """Compensation only (the app's own database write failed after the Keycloak user was created). Never raises."""
        try:
            self._request("DELETE", f"/users/{quote(kc_id, safe='')}")
        except Exception as e:  # noqa: BLE001
            log.error("COMPENSATION FAILED: keycloak user %s must be removed by hand (%s)", kc_id, type(e).__name__)


_instance: Provisioner | None = None
_instance_lock = threading.Lock()


def _dotenv(path: str = ".env") -> dict[str, str]:
    """KEY=VALUE lines of the app's own .env (the apps read it through their settings class, so it is not in os.environ)."""
    out: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def get_provisioner() -> Provisioner:
    """The process-wide Provisioner, built from the environment (then the app's .env) on first use."""
    global _instance
    with _instance_lock:
        if _instance is None:
            env = {**_dotenv(), **os.environ}
            _instance = Provisioner(
                env.get("KEYCLOAK_ISSUER") or env.get("PORTAL_KEYCLOAK_ISSUER", ""),
                env.get("KEYCLOAK_ADMIN_CLIENT_ID") or env.get("PORTAL_KEYCLOAK_ADMIN_CLIENT_ID", ""),
                env.get("KEYCLOAK_ADMIN_CLIENT_SECRET") or env.get("PORTAL_KEYCLOAK_ADMIN_CLIENT_SECRET", ""),
                env.get("KEYCLOAK_PROVISION", "optional"),
            )
        return _instance


def reset_for_tests() -> None:
    global _instance
    with _instance_lock:
        _instance = None
