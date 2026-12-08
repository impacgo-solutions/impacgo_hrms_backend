"""HRMS <-> Keycloak glue (app/keycloak_sync.py and its hook points). No database and no network: Keycloak is a fake provisioner, the
session listeners run on an in-memory SQLite session, the portal-row SQL runs against a mock session.

    cd backend && python -m pytest tests/test_keycloak_sync.py -v

The "hook point" tests at the bottom import the real routers / access_lifecycle; they are skipped when the full HRMS dependency set
(nh3, PyJWT, psycopg2, ...) is not installed in the interpreter running the tests.
"""
from __future__ import annotations

import os
import sys
import uuid
from contextlib import contextmanager
from unittest import mock

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import keycloak_provision as kp  # noqa: E402
from app import keycloak_sync as ks  # noqa: E402

PASSWORD = "Temp-Passw0rd!"


class FakeProv:
    """Stands in for keycloak_provision.Provisioner."""

    def __init__(self, ensure=None, reset=True, enabled=True):
        self.ensure, self.reset, self.enabled = ensure, reset, enabled
        self.calls: list[tuple] = []

    def _go(self, v):
        if isinstance(v, Exception):
            raise v
        return v

    def ensure_user(self, email, first, last, password, temporary=True):
        self.calls.append(("ensure_user", email, first, last, password))
        return self._go(self.ensure if self.ensure is not None else kp.KcResult("kc-1", True))

    def reset_password(self, email, password, first="", last=""):
        self.calls.append(("reset_password", email, password, first, last))
        return self._go(self.reset)

    def set_enabled(self, email, enabled):
        self.calls.append(("set_enabled", email, enabled))
        return self._go(self.enabled)

    def delete_user(self, kc_id):
        self.calls.append(("delete_user", kc_id))

    def names(self):
        return [c[0] for c in self.calls]


@pytest.fixture
def prov(monkeypatch):
    p = FakeProv()
    monkeypatch.setattr(ks, "get_provisioner", lambda: p)
    return p


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    s = Session(engine)
    s.execute(text("select 1"))  # begin the transaction
    yield s
    s.close()
    engine.dispose()


class RecordingDb:
    """Mock session for the portal SQL: records statements, begin_nested is a no-op context manager."""

    def __init__(self, fail_on=None):
        self.info, self.sql, self.fail_on = {}, [], fail_on

    @contextmanager
    def begin_nested(self):
        yield

    def execute(self, stmt, params=None):
        self.sql.append((str(stmt), dict(params or {})))
        if self.fail_on:
            raise self.fail_on


def _provision(db, **kw):
    args = dict(email="Ann.Lee@Example.com", first_name="Ann", last_name="Lee", password=PASSWORD, user_id=uuid.uuid4(),
                role_id=uuid.uuid4(), tenant_slug="acme", actor_id=uuid.uuid4())
    args.update(kw)
    return ks.provision_user(db, **args)


# -- create: success -------------------------------------------------------------------------------------------------
def test_create_calls_keycloak_with_split_name_and_writes_portal_rows(prov):
    db, uid, rid = RecordingDb(), uuid.uuid4(), uuid.uuid4()
    result = _provision(db, user_id=uid, role_id=rid)
    assert result == kp.KcResult("kc-1", True)
    assert prov.calls == [("ensure_user", "Ann.Lee@Example.com", "Ann", "Lee", PASSWORD)]
    kinds = [s.split("(")[0].strip() for s, _ in db.sql]
    assert kinds == ["INSERT INTO public.portal_identities", "INSERT INTO public.portal_user_access", "INSERT INTO public.portal_user_roles"]
    assert all("ON CONFLICT" in s for s, _ in db.sql)  # idempotent
    ident, access, roles = (p for _, p in db.sql)
    assert ident["s"] == "kc-1" and ident["u"] == str(uid) and ident["e"] == "ann.lee@example.com"
    assert access["app"] == "hrms"  # the portal's app code for this application
    assert roles["r"] == str(rid) and roles["t"] == "acme"
    assert db.info[ks._CREATED] == ["kc-1"]


def test_portal_role_row_only_when_the_role_is_known(prov):
    db = RecordingDb()
    _provision(db, role_id=None)
    assert [s.split("(")[0].strip() for s, _ in db.sql] == ["INSERT INTO public.portal_identities", "INSERT INTO public.portal_user_access"]


def test_access_row_merges_the_app_into_an_existing_list():
    sql = RecordingDb()
    ks.link_portal(sql, kc_id="k", user_id=uuid.uuid4(), email="a@x.com")
    access_sql = sql.sql[1][0]
    assert "DO UPDATE SET apps = array_append" in access_sql and "ANY (portal_user_access.apps)" in access_sql


def test_existing_keycloak_user_is_linked_but_never_deleted_on_rollback(prov, session):
    prov.ensure = kp.KcResult("kc-old", False)
    db = RecordingDb()
    assert _provision(db).created is False
    assert ks._CREATED not in db.info
    session.info.update(db.info)
    session.rollback()
    assert "delete_user" not in prov.names()


# -- create: failures before the commit ------------------------------------------------------------------------------
@pytest.mark.parametrize("exc", [kp.KcUnavailable("down"), kp.KcError("bad request"), kp.KcNotConfigured("keycloak is not configured")])
def test_keycloak_failure_is_a_502_and_nothing_is_written(prov, exc):
    prov.ensure = exc
    db = RecordingDb()
    with pytest.raises(HTTPException) as e:
        _provision(db)
    assert e.value.status_code == 502
    assert e.value.detail == "Could not create the user in Keycloak, nothing was saved"
    assert db.sql == [] and ks._CREATED not in db.info


def test_password_policy_is_a_422_with_keycloaks_message(prov):
    prov.ensure = kp.KcPasswordPolicy("Invalid password: minimum length 12")
    with pytest.raises(HTTPException) as e:
        _provision(RecordingDb())
    assert e.value.status_code == 422 and e.value.detail == "Invalid password: minimum length 12"


def test_optional_and_not_configured_keeps_the_app_user_and_skips_keycloak(monkeypatch):
    unconfigured = kp.Provisioner("", "", "", "optional")  # no network is ever attempted
    monkeypatch.setattr(ks, "get_provisioner", lambda: unconfigured)
    db = RecordingDb()
    assert _provision(db) is None
    assert db.sql == [] and ks._CREATED not in db.info


def test_required_and_not_configured_refuses_with_502(monkeypatch):
    monkeypatch.setattr(ks, "get_provisioner", lambda: kp.Provisioner("", "", "", "required"))
    with pytest.raises(HTTPException) as e:
        _provision(RecordingDb())
    assert e.value.status_code == 502


@pytest.mark.parametrize("email", ["9876543210@phone.retail.impacgo.com", "", None, "no-at-sign"])
def test_synthetic_or_missing_email_skips_keycloak(prov, email):
    db = RecordingDb()
    assert _provision(db, email=email) is None
    assert prov.calls == [] and db.sql == []


# -- create: failure AFTER Keycloak created the user -> it is deleted again --------------------------------------------
def test_db_commit_failure_after_create_deletes_the_keycloak_user(prov, session):
    db = RecordingDb()
    _provision(db)
    session.info.update(db.info)

    def boom(_session):
        raise RuntimeError("db down")

    event.listen(session, "before_commit", boom)
    with pytest.raises(RuntimeError):
        session.commit()
    session.close()  # what get_db's finally (or the router's db.rollback()) does after the failed commit
    assert ("delete_user", "kc-1") in prov.calls
    assert not session.info.get(ks._CREATED)


def test_commit_success_keeps_the_keycloak_user(prov, session):
    db = RecordingDb()
    _provision(db)
    session.info.update(db.info)
    session.commit()
    assert "delete_user" not in prov.names() and ks._CREATED not in session.info


def test_explicit_rollback_and_close_without_commit_delete_the_keycloak_user(prov, session):
    db = RecordingDb()
    _provision(db)
    session.info.update(db.info)
    session.rollback()
    assert prov.names().count("delete_user") == 1
    session.execute(text("select 1"))
    db2 = RecordingDb()
    prov.ensure = kp.KcResult("kc-2", True)
    _provision(db2)
    session.info.update(db2.info)
    session.close()  # a request that raised and never committed
    assert ("delete_user", "kc-2") in prov.calls


def test_undo_on_error_removes_only_users_created_inside_the_savepoint(prov, session):
    session.info[ks._CREATED] = ["kc-earlier"]
    with pytest.raises(ValueError):
        with ks.undo_on_error(session):
            session.info[ks._CREATED].append("kc-in-savepoint")
            raise ValueError("employee rejected")
    assert prov.calls == [("delete_user", "kc-in-savepoint")]
    assert session.info[ks._CREATED] == ["kc-earlier"]
    with ks.undo_on_error(session):  # no error: nothing deleted
        session.info[ks._CREATED].append("kc-fine")
    assert prov.names() == ["delete_user"] and session.info[ks._CREATED] == ["kc-earlier", "kc-fine"]


# -- portal tables absent (a database without the portal migrations) ---------------------------------------------------
def test_missing_portal_table_is_tolerated():
    db = RecordingDb(fail_on=ProgrammingError("INSERT", {}, Exception('relation "public.portal_identities" does not exist')))
    ks.link_portal(db, kc_id="k", user_id=uuid.uuid4(), email="a@x.com")  # no exception


def test_other_database_errors_are_not_swallowed():
    db = RecordingDb(fail_on=OperationalError("INSERT", {}, Exception("connection lost")))
    with pytest.raises(OperationalError):
        ks.link_portal(db, kc_id="k", user_id=uuid.uuid4(), email="a@x.com")


# -- deactivate / activate: best effort, after the commit -------------------------------------------------------------
def test_disable_runs_after_commit(prov, session):
    ks.queue_enabled(session, "Ann@Example.com", False)
    assert prov.calls == []  # not before the commit
    session.commit()
    assert prov.calls == [("set_enabled", "ann@example.com", False)]


def test_rolled_back_deactivation_never_reaches_keycloak(prov, session):
    ks.queue_enabled(session, "ann@example.com", False)
    session.rollback()
    session.execute(text("select 1"))
    session.commit()
    assert prov.calls == []


def test_keycloak_down_never_blocks_the_apps_own_deactivation(prov, session):
    prov.enabled = kp.KcUnavailable("down")
    ks.queue_enabled(session, "ann@example.com", False)
    session.commit()  # no exception
    assert prov.names() == ["set_enabled"]


def test_synthetic_email_is_never_sent_to_keycloak(prov, session):
    ks.queue_enabled(session, "1@phone.retail.impacgo.com", False)
    ks.queue_enabled(session, None, True)
    session.commit()
    assert prov.calls == []


# -- admin password reset: both stay in step --------------------------------------------------------------------------
def test_reset_calls_keycloak_with_the_new_password(prov):
    ks.reset_password_or_raise("Ann@Example.com", PASSWORD, "Ann", "Lee")
    assert prov.calls == [("reset_password", "Ann@Example.com", PASSWORD, "Ann", "Lee")]


@pytest.mark.parametrize("exc,status", [(kp.KcUnavailable("down"), 502), (kp.KcError("x"), 502), (kp.KcPasswordPolicy("too short"), 422)])
def test_reset_failure_raises_so_the_caller_can_leave_the_app_password_alone(prov, exc, status):
    prov.reset = exc
    with pytest.raises(HTTPException) as e:
        ks.reset_password_or_raise("ann@example.com", PASSWORD)
    assert e.value.status_code == status


def test_reset_skips_synthetic_email(prov):
    ks.reset_password_or_raise("1@phone.retail.impacgo.com", PASSWORD)
    assert prov.calls == []


def test_split_name_and_generated_password():
    assert ks.split_name("Ann Marie Lee") == ("Ann", "Marie Lee") and ks.split_name("Ann") == ("Ann", "") and ks.split_name(None) == ("", "")
    a, b = ks.generate_password(), ks.generate_password()
    assert a != b and len(a) >= 20


# -- hook points (need the full HRMS dependency set) ------------------------------------------------------------------
try:  # pragma: no cover - depends on the interpreter
    from app import access_lifecycle
    from app.routers import employees as employees_api
    from app.routers import user_roles, worktrack
except Exception:  # noqa: BLE001
    access_lifecycle = employees_api = user_roles = worktrack = None

needs_app = pytest.mark.skipif(user_roles is None, reason="full HRMS dependencies not installed")


def _fake_user():
    emp = mock.Mock(work_email="ann@example.com")
    return mock.Mock(id=uuid.uuid4(), company_id=uuid.uuid4(), email="ann@example.com", full_name="Ann Lee", employee=emp)


@needs_app
def test_admin_reset_endpoint_keycloak_failure_changes_nothing(prov):
    prov.reset = kp.KcUnavailable("down")
    user, admin, db = _fake_user(), mock.Mock(id=uuid.uuid4()), mock.MagicMock()
    admin.company_id = user.company_id
    db.get.return_value = user
    payload = mock.Mock(new_password=PASSWORD)
    with mock.patch.object(user_roles.role_tiers, "user_management_error", return_value=None), \
         mock.patch.object(user_roles.crud, "reset_user_password") as reset_db, \
         mock.patch.object(user_roles.crud, "create_audit_log"), \
         mock.patch.object(user_roles.auth_state, "bump_token_version"), \
         mock.patch.object(user_roles.auth_state, "public_user_id_for_core_user"), \
         mock.patch.object(user_roles.security, "hash_password", return_value="h"):
        with pytest.raises(HTTPException) as e:
            user_roles.reset_user_password(user.id, payload, db=db, current_user=admin)
    assert e.value.status_code == 502
    db.rollback.assert_called_once()
    db.commit.assert_not_called()  # the app password is not changed
    reset_db.assert_called_once()  # staged, then rolled back


@needs_app
def test_admin_reset_endpoint_success_updates_both(prov):
    user, admin, db = _fake_user(), mock.Mock(id=uuid.uuid4()), mock.MagicMock()
    admin.company_id = user.company_id
    db.get.return_value = user
    with mock.patch.object(user_roles.role_tiers, "user_management_error", return_value=None), \
         mock.patch.object(user_roles.crud, "reset_user_password"), mock.patch.object(user_roles.crud, "create_audit_log"), \
         mock.patch.object(user_roles.auth_state, "bump_token_version"), \
         mock.patch.object(user_roles.auth_state, "public_user_id_for_core_user"), \
         mock.patch.object(user_roles.security, "hash_password", return_value="h"):
        user_roles.reset_user_password(user.id, mock.Mock(new_password=PASSWORD), db=db, current_user=admin)
    assert prov.calls == [("reset_password", "ann@example.com", PASSWORD, "Ann", "Lee")]
    db.commit.assert_called_once()


@needs_app
def test_worktrack_self_service_password_change_never_touches_keycloak(prov):
    user, db = _fake_user(), mock.MagicMock()
    with mock.patch.object(worktrack.crud, "reset_user_password"), mock.patch.object(worktrack.crud, "create_audit_log"), \
         mock.patch.object(worktrack.auth_state, "bump_token_version"), \
         mock.patch.object(worktrack.auth_state, "public_user_id_for_core_user"), \
         mock.patch.object(worktrack.auth_state, "invalidate"), mock.patch.object(worktrack.security, "hash_password", return_value="h"):
        worktrack._set_password(db, user, user, PASSWORD)  # POST /me/password
        assert prov.calls == []
        prov.reset = kp.KcUnavailable("down")
        with pytest.raises(HTTPException) as e:  # the admin RPC
            worktrack._set_password(db, mock.Mock(company_id=user.company_id, id=uuid.uuid4()), user, PASSWORD, sync_keycloak=True)
    assert e.value.status_code == 502


@needs_app
def test_deactivation_and_reactivation_queue_a_keycloak_toggle(prov):
    emp, core = mock.Mock(id=uuid.uuid4(), work_email="ann@example.com"), mock.Mock(id=uuid.uuid4(), email="old@example.com", status="active")
    db = mock.MagicMock()
    db.info = {}
    with mock.patch.object(access_lifecycle.crud, "get_core_user_by_employee_id", return_value=core), \
         mock.patch.object(access_lifecycle.auth_state, "public_user_id_for_core_user", return_value=None), \
         mock.patch.object(access_lifecycle.auth_state, "invalidate"), mock.patch.object(access_lifecycle.ws_manager, "queue_close"), \
         mock.patch.object(access_lifecycle, "access_blocked", side_effect=[True, False]):
        assert access_lifecycle.sync_login_access(db, emp) == "deactivated"
        assert db.info[ks._ENABLE] == [("ann@example.com", False)]
        core.status = "inactive"
        assert access_lifecycle.sync_login_access(db, emp) == "reactivated"
    assert db.info[ks._ENABLE] == [("ann@example.com", False), ("ann@example.com", True)]


@needs_app
def test_create_employee_endpoint_rolls_back_and_returns_the_keycloak_502():
    """POST /api/employees: crud.create_employee (sync_keycloak=True) raising the 502 -> db.rollback(), same 502 to the client, no commit."""
    db, admin = mock.MagicMock(), mock.Mock(id=uuid.uuid4(), company_id=uuid.uuid4())
    payload = mock.MagicMock(employment_type="full_time", work_mode=None, contract_start_date=None, role_name="Employee", domain=None,
                             rate_amount=None, rate_currency=None, employee_code=None, custom_fields={},
                             stipend_enabled=False, stipend_monthly=None)
    boom = HTTPException(status_code=502, detail=ks.CREATE_FAILED)
    input_error = employees_api.ev.EmployeeInputError
    with mock.patch.object(employees_api, "crud") as crud, mock.patch.object(employees_api, "ev") as ev, \
         mock.patch.object(employees_api, "form_config"), mock.patch.object(employees_api, "role_tiers") as tiers, \
         mock.patch.object(employees_api, "currencies"):
        ev.EmployeeInputError = input_error
        ev.check_employee_options.return_value = ("full_time", None)
        ev.check_personal_options.return_value = {"gender": None, "marital_status": None}
        ev.normalize_employment_type.return_value = "Full Time"
        tiers.role_assignment_error.return_value = None
        crud.validate_against_field_rules.return_value = None
        crud.get_employee_id_format.return_value = mock.Mock(generation_mode="auto")
        crud.create_employee.side_effect = boom
        with pytest.raises(HTTPException) as e:
            employees_api.create_employee(payload, db=db, current_user=admin)
    assert e.value.status_code == 502 and "nothing was saved" in e.value.detail
    assert crud.create_employee.call_args.kwargs == {"sync_keycloak": True, "actor_id": admin.id}
    db.rollback.assert_called_once()
    db.commit.assert_not_called()
