"""Tests for keycloak_provision.py with a mocked Keycloak (httpx.MockTransport). Run: cd backend && python -m pytest tests/test_keycloak_provision.py"""
import json
import os
import sys

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import keycloak_provision as kp  # noqa: E402


class FakeKc:
    def __init__(self):
        self.users = {}  # id -> dict
        self.calls = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        p, m = request.url.path, request.method
        self.calls.append((m, p))
        if p.endswith("/protocol/openid-connect/token"):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 300})
        if p.endswith("/admin/realms/impacgo/users") and m == "GET":
            em = request.url.params.get("email", "")
            return httpx.Response(200, json=[u for u in self.users.values() if u["email"] == em])
        if p.endswith("/admin/realms/impacgo/users") and m == "POST":
            body = json.loads(request.content)
            if "weak" in body["credentials"][0]["value"]:
                return httpx.Response(400, json={"errorMessage": "Invalid password: minimum length 8 (weak)"})
            uid = f"id-{len(self.users) + 1}"
            self.users[uid] = {"id": uid, "email": body["email"], "username": body["username"], "enabled": body["enabled"], "creds": body["credentials"]}
            return httpx.Response(201, headers={"location": f"https://kc/admin/realms/impacgo/users/{uid}"})
        if "/reset-password" in p and m == "PUT":
            self.users[p.split("/")[-2]]["creds"] = [json.loads(request.content)]
            return httpx.Response(204)
        if m == "PUT":
            self.users[p.rsplit("/", 1)[-1]]["enabled"] = json.loads(request.content)["enabled"]
            return httpx.Response(204)
        if m == "DELETE":
            self.users.pop(p.rsplit("/", 1)[-1], None)
            return httpx.Response(204)
        return httpx.Response(404)


def make(mode="optional", configured=True):
    fake = FakeKc()
    pv = kp.Provisioner("https://kc/realms/impacgo", "cid" if configured else "", "sec" if configured else "", mode, transport=httpx.MockTransport(fake.handler))
    return pv, fake


def test_creates_a_temporary_password_user():
    pv, fake = make()
    r = pv.ensure_user("A@X.com", "Ann", "Lee", "Passw0rd!")
    assert r and r.created and fake.users[r.kc_id]["email"] == "a@x.com"
    assert fake.users[r.kc_id]["creds"][0]["temporary"] is True


def test_existing_user_is_reused_not_changed():
    pv, fake = make()
    first = pv.ensure_user("a@x.com", "Ann", "Lee", "Passw0rd!")
    again = pv.ensure_user("a@x.com", "Ann", "Lee", "Other-pass1")
    assert again.kc_id == first.kc_id and again.created is False and len(fake.users) == 1


def test_not_configured_optional_skips_and_required_refuses():
    pv, fake = make("optional", configured=False)
    assert pv.ensure_user("a@x.com", "A", "B", "Passw0rd!") is None and not fake.calls
    pv, _ = make("required", configured=False)
    with pytest.raises(kp.KcNotConfigured):
        pv.ensure_user("a@x.com", "A", "B", "Passw0rd!")


def test_off_never_calls_keycloak():
    pv, fake = make("off")
    assert pv.ensure_user("a@x.com", "A", "B", "Passw0rd!") is None and pv.set_enabled("a@x.com", False) is False and not fake.calls


def test_password_policy_is_reported_without_the_password():
    pv, _ = make()
    with pytest.raises(kp.KcPasswordPolicy) as e:
        pv.ensure_user("a@x.com", "A", "B", "weak-pass")
    assert "weak-pass" not in e.value.message


def test_disable_enable_and_reset():
    pv, fake = make()
    r = pv.ensure_user("a@x.com", "A", "B", "Passw0rd!")
    assert pv.set_enabled("a@x.com", False) and fake.users[r.kc_id]["enabled"] is False
    assert pv.set_enabled("nobody@x.com", False) is False
    assert pv.reset_password("a@x.com", "NewPassw0rd!") and fake.users[r.kc_id]["creds"][0]["temporary"] is True


def test_reset_creates_a_missing_user():
    pv, fake = make()
    assert pv.reset_password("new@x.com", "Passw0rd!", "New", "Person") and len(fake.users) == 1


def test_delete_never_raises():
    pv, fake = make()
    r = pv.ensure_user("a@x.com", "A", "B", "Passw0rd!")
    pv.delete_user(r.kc_id)
    assert not fake.users
    pv.delete_user("missing")  # no exception
