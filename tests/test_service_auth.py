"""Login, sessions, rate limiting, CSRF and the disabled mode."""

from __future__ import annotations

import base64

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from organizer.api.app import create_app
from organizer.api.auth import SESSION_COOKIE, AuthConfigError
from organizer.config import AuthCfg, Settings, load_settings
from pydantic import SecretStr

H = {"X-Requested-With": "organizer"}
PASSWORD = "correct horse battery staple"
_HASHER = PasswordHasher(time_cost=1, memory_cost=1024, parallelism=1)  # fast for tests
PW_HASH = _HASHER.hash(PASSWORD)


def auth_settings(tmp_path) -> Settings:
    return Settings(data_dir=tmp_path / "data", scheduler_enabled=False,
                    auth=AuthCfg(admin_user="admin", admin_password_hash=SecretStr(PW_HASH),
                                 session_secret=SecretStr("s" * 40)))


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(auth_settings(tmp_path))) as c:
        yield c


def login(c: TestClient, password: str = PASSWORD, user: str = "admin"):
    return c.post("/api/auth/login", json={"username": user, "password": password}, headers=H)


def test_health_is_public(client):
    r = client.get("/api/health")
    assert r.status_code == 200 and r.json()["status"] == "ok" and r.json()["db"] == "ok"


def test_routes_need_a_session(client):
    for path in ("/api/stats", "/api/status", "/api/projects", "/api/auth/me", "/api/audit"):
        assert client.get(path).status_code == 401, path


def test_login_ok_sets_hardened_cookie(client):
    r = login(client)
    assert r.status_code == 200 and r.json() == {"user": "admin"}
    cookie = r.headers["set-cookie"]
    assert SESSION_COOKIE in cookie and "HttpOnly" in cookie and "samesite=lax" in cookie.lower()
    assert "Secure" not in cookie  # LAN over plain HTTP by default
    assert client.get("/api/auth/me").json() == {"user": "admin"}
    assert client.get("/api/stats").status_code == 200


def test_secure_cookie_flag(tmp_path):
    s = auth_settings(tmp_path)
    s.auth.secure_cookies = True
    with TestClient(create_app(s)) as c:
        assert "Secure" in login(c).headers["set-cookie"]


def test_bad_credentials_are_audited_without_password(client):
    assert login(client, "wrong password").status_code == 401
    assert login(client, user="root").status_code == 401
    client.cookies.clear()
    assert login(client).status_code == 200
    audit = client.get("/api/audit", params={"action": "auth.login_failed"}).json()
    assert audit["total"] == 2
    blob = str(audit)
    assert "wrong password" not in blob and PASSWORD not in blob
    assert client.get("/api/audit", params={"action": "auth.login"}).json()["total"] == 1


def test_rate_limit_after_five_failures(client):
    for _ in range(5):
        assert login(client, "nope").status_code == 401
    r = login(client)  # even the right password is refused while limited
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0


def test_tampered_cookie_rejected(client):
    login(client)
    token = client.cookies.get(SESSION_COOKIE)
    payload, _, rest = token.partition(".")
    forged = ("x" if payload[0] != "x" else "y") + payload[1:] + "." + rest
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE, forged)
    assert client.get("/api/auth/me").status_code == 401


def test_logout_ends_session(client):
    login(client)
    token = client.cookies.get(SESSION_COOKIE)
    assert client.post("/api/auth/logout", headers=H).json() == {"ok": True}
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE, token)  # replaying the old cookie no longer works
    assert client.get("/api/auth/me").status_code == 401


def test_csrf_header_required_on_state_changes(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
    assert r.status_code == 403 and "X-Requested-With" in r.json()["detail"]
    login(client)
    assert client.put("/api/settings", json={}).status_code == 403
    assert client.put("/api/settings", json={}, headers=H).status_code == 200


def test_cross_origin_refused(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": PASSWORD},
                    headers={**H, "Origin": "http://evil.example"})
    assert r.status_code == 403
    r = client.post("/api/auth/login", json={"username": "admin", "password": PASSWORD},
                    headers={**H, "Origin": "http://testserver"})
    assert r.status_code == 200


def test_disabled_mode_needs_no_login(tmp_path, settings):
    with TestClient(create_app(settings)) as c:
        assert c.get("/api/stats").status_code == 200
        assert c.get("/api/auth/me").json() == {"user": "admin"}


@pytest.mark.parametrize("missing", ["hash", "secret"])
def test_refuses_to_start_without_hash_or_secret(tmp_path, missing):
    s = auth_settings(tmp_path)
    if missing == "hash":
        s.auth.admin_password_hash = None
    else:
        s.auth.session_secret = None
    with pytest.raises(AuthConfigError, match="Refusing to start"):
        create_app(s)


def test_b64_hash_env_is_decoded(monkeypatch, tmp_path):
    monkeypatch.setenv("ORGANIZER_ADMIN_PASSWORD_HASH", "b64:" + base64.b64encode(PW_HASH.encode()).decode())
    monkeypatch.setenv("ORGANIZER_SESSION_SECRET", "x" * 40)
    monkeypatch.setenv("ORGANIZER_DATA_DIR", str(tmp_path / "d"))
    monkeypatch.setenv("ORGANIZER_SCHEDULER_ENABLED", "false")
    s = load_settings(tmp_path / "missing.yaml")
    assert s.auth.admin_password_hash.get_secret_value() == PW_HASH
    with TestClient(create_app(s)) as c:
        assert login(c).status_code == 200


def test_validation_errors_do_not_echo_input(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": ""}, headers=H)
    assert r.status_code == 422 and isinstance(r.json()["detail"], str)
    assert "input" not in str(r.json()["errors"])
