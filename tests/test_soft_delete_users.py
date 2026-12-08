"""Phase 3 soft delete of USERS: delete / restore / list-deleted, login + token rejection, email reuse (D1), Keycloak (mocked).

    cd backend && venv/Scripts/python -m unittest tests.test_soft_delete_users -v

Needs db/021_soft_delete_users.sql applied. Runs against the configured database inside a transaction that is ALWAYS rolled
back (tenant acme by default, ACCESS_TEST_TENANT to override). Keycloak is never called: keycloak_users is monkeypatched.
"""

from __future__ import annotations

import os
import sys
import unittest
import uuid
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import select, text  # noqa: E402

from app import auth_state, crud, deps, keycloak_users, models, schemas, security, user_soft_delete  # noqa: E402
from app.routers import auth as auth_api  # noqa: E402
from tests.test_employee_access_lifecycle import PASSWORD, _Base  # noqa: E402


class _KC:
    """Stand-in for keycloak_users: records calls, can be told to fail."""

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.calls: list[tuple[str, object]] = []

    def disable_keycloak_user(self, sub):
        self.calls.append(("disable", sub))
        if self.fail:
            raise keycloak_users.KeycloakUsersError("Keycloak is not reachable")
        return True

    def enable_keycloak_user(self, sub):
        self.calls.append(("enable", sub))
        if self.fail:
            raise keycloak_users.KeycloakUsersError("Keycloak is not reachable")
        return True

    def logout_sessions(self, sub):
        self.calls.append(("logout", sub))
        return True


class KeycloakHelperTests(unittest.TestCase):
    """No database: the copied helper is importable and skips cleanly when unconfigured."""

    def test_unconfigured_is_skipped_not_raised(self):
        with mock.patch.object(keycloak_users, "_cfg", return_value=None):
            self.assertFalse(keycloak_users.disable_keycloak_user("abc"))
            self.assertFalse(keycloak_users.enable_keycloak_user("abc"))
            self.assertFalse(keycloak_users.logout_sessions("abc"))

    def test_no_link_is_skipped(self):
        self.assertFalse(keycloak_users.disable_keycloak_user(None))


class _UserBase(_Base):
    def setUp(self):
        super().setUp()
        self.kc = _KC()
        for name in ("disable_keycloak_user", "enable_keycloak_user", "logout_sessions"):
            mock.patch.object(keycloak_users, name, getattr(self.kc, name)).start()
        mock.patch.object(keycloak_users, "keycloak_sub_for", lambda db, uid: "kc-sub-" + str(uid)).start()
        # the savepoint session commits for real inside the outer rollback-only transaction
        self.owner = self._owner()
        self.employee, self.user = self._pick_employee(self.owner)
        self.email = self._set_password(self.user)

    def _delete(self, reason="left the company"):
        return user_soft_delete.soft_delete_user(self.db, self.owner, self.user.id, reason)

    def _pub_row(self):
        pid = user_soft_delete._public_id(self.db, self.user, deleted=True) or user_soft_delete._public_id(
            self.db, self.user, deleted=False)
        return self.db.execute(
            text("SELECT is_active, deleted_at, deleted_by, delete_reason, purge_after, token_version "
                 "FROM public.users WHERE id = :p"), {"p": pid}).first()


class DeleteTests(_UserBase):
    def test_delete_marks_every_table_and_disables_keycloak(self):
        tv_before = self._public(self.user).token_version
        out = self._delete()
        self.assertTrue(out["ok"])
        self.assertEqual(out["keycloak"], "disabled")
        self.assertIn(("disable", "kc-sub-" + str(self._pub_id())), self.kc.calls)
        row = self._pub_row()
        self.assertFalse(row.is_active)
        self.assertIsNotNone(row.deleted_at)
        self.assertEqual(row.delete_reason, "left the company")
        self.assertGreater(row.token_version, tv_before)
        core = self.db.execute(
            text("SELECT status, deleted_at FROM core_users WHERE id = :i"), {"i": self.user.id}).first()
        self.assertEqual(core.status, "inactive")
        self.assertIsNotNone(core.deleted_at)

    def _pub_id(self):
        return user_soft_delete._public_id(self.db, self.user, deleted=True)

    def test_deleted_user_cannot_sign_in_and_gets_the_generic_401(self):
        self._delete()
        with self.assertRaises(HTTPException) as ctx:
            auth_api.login(schemas.LoginRequest(email=self.email, password=PASSWORD), self.db)
        self.assertEqual(ctx.exception.status_code, 401)

    def test_existing_token_is_rejected(self):
        token = auth_api.login(schemas.LoginRequest(email=self.email, password=PASSWORD), self.db).access_token
        self.assertEqual(deps.authenticate_token(token, self.db).id, self.user.id)
        self._delete()
        self.db.expire_all()
        with self.assertRaises(HTTPException) as ctx:
            deps.authenticate_token(token, self.db)
        self.assertEqual(ctx.exception.status_code, 401)

    def test_hidden_from_normal_lists_and_shown_in_deleted_list(self):
        self._delete()
        self.db.expire_all()
        self.assertNotIn(self.user.id, [u.id for u in crud.list_users(self.db, self.owner.company_id)])
        deleted = user_soft_delete.list_deleted_users(self.db, self.owner.company_id)
        mine = [d for d in deleted if d["id"] == str(self.user.id)]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["delete_reason"], "left the company")
        self.assertNotIn("password_hash", mine[0])

    def test_keycloak_failure_aborts_the_delete(self):
        self.kc.fail = True
        with self.assertRaises(HTTPException) as ctx:
            self._delete()
        self.assertEqual(ctx.exception.status_code, 502)
        self.assertIn("Nothing was changed", ctx.exception.detail)
        self.db.expire_all()
        self.assertIsNone(self.db.execute(
            text("SELECT deleted_at FROM core_users WHERE id = :i"), {"i": self.user.id}).scalar())

    def test_cannot_delete_yourself_or_twice(self):
        with self.assertRaises(HTTPException) as ctx:
            user_soft_delete.soft_delete_user(self.db, self.owner, self.owner.id, None)
        self.assertEqual(ctx.exception.status_code, 400)
        self._delete()
        with self.assertRaises(HTTPException) as ctx:
            self._delete()
        self.assertEqual(ctx.exception.status_code, 409)

    def test_email_of_a_deleted_user_is_refused_for_a_new_account(self):
        self._delete()
        self.assertTrue(crud.email_belongs_to_deleted_user(self.db, self.email))
        self.assertFalse(crud.email_belongs_to_deleted_user(self.db, f"nobody-{uuid.uuid4().hex}@example.invalid"))


class RestoreTests(_UserBase):
    def test_restore_makes_the_user_active_and_able_to_sign_in(self):
        self._delete()
        out = user_soft_delete.restore_user(self.db, self.owner, self.user.id)
        self.assertTrue(out["ok"])
        self.assertIn("enable", [c[0] for c in self.kc.calls])
        row = self._pub_row()
        self.assertTrue(row.is_active)
        self.assertIsNone(row.deleted_at)
        self.assertIsNone(row.purge_after)
        self.db.expire_all()
        self.assertEqual(self.db.get(models.User, self.user.id).status, "active")
        self.assertTrue(auth_api.login(schemas.LoginRequest(email=self.email, password=PASSWORD), self.db).access_token)

    def test_restore_conflicts_when_a_live_user_took_the_email(self):
        self._delete()
        pid = user_soft_delete._public_id(self.db, self.user, deleted=True)
        pub = self.db.execute(text("SELECT * FROM public.users WHERE id = :p"), {"p": pid}).mappings().first()
        clone = {k: v for k, v in pub.items() if k not in ("id", "employee_id")}
        clone.update(id=uuid.uuid4(), deleted_at=None, deleted_by=None, delete_reason=None, purge_after=None)
        cols = ", ".join(clone)
        self.db.execute(text(f"INSERT INTO public.users ({cols}) VALUES ({', '.join(':' + c for c in clone)})"), clone)
        with self.assertRaises(HTTPException) as ctx:
            user_soft_delete.restore_user(self.db, self.owner, self.user.id)
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail["code"], "email_in_use")

    def test_restore_of_a_live_user_is_404(self):
        with self.assertRaises(HTTPException) as ctx:
            user_soft_delete.restore_user(self.db, self.owner, self.user.id)
        self.assertEqual(ctx.exception.status_code, 404)

    def test_restore_keycloak_failure_rolls_back(self):
        self._delete()
        self.kc.fail = True
        with self.assertRaises(HTTPException) as ctx:
            user_soft_delete.restore_user(self.db, self.owner, self.user.id)
        self.assertEqual(ctx.exception.status_code, 502)
        self.db.expire_all()
        self.assertIsNotNone(self.db.execute(
            text("SELECT deleted_at FROM core_users WHERE id = :i"), {"i": self.user.id}).scalar())


if __name__ == "__main__":
    unittest.main()
