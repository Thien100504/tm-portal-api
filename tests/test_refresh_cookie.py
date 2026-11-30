"""The refresh token lives in an HttpOnly cookie for the web app."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.database import get_db
import importlib

auth_router = importlib.import_module("app.modules.auth.router")


class FakeRedis:
    def __init__(self):
        self.data = {}

    async def get(self, k):
        return self.data.get(k)

    async def set(self, k, v, nx=False, ex=None):
        if nx and k in self.data:
            return None
        self.data[k] = v
        return True

    async def setex(self, k, ttl, v):
        self.data[k] = v

    async def exists(self, k):
        return int(k in self.data)

    async def delete(self, *k):
        for x in k:
            self.data.pop(x, None)

    async def incr(self, k):
        self.data[k] = int(self.data.get(k, 0)) + 1
        return self.data[k]

    async def expire(self, k, s):
        pass

    async def ttl(self, k):
        return 60

    async def aclose(self):
        pass


@pytest.fixture
def client():
    user = SimpleNamespace(
        id=uuid.uuid4(),
        password_hash="h",
        is_active=True,
        password_changed_at=None,
        email="lan@example.com",
    )
    db = MagicMock(get=AsyncMock(return_value=user))
    app = FastAPI()
    app.include_router(auth_router.router, prefix="/api/v1/auth")
    app.dependency_overrides[get_db] = lambda: db
    redis = FakeRedis()
    with (
        patch.object(auth_router, "redis_client", lambda: redis),
        patch("app.modules.auth.dependencies.redis_client", lambda: redis),
        patch.object(
            auth_router.user_manager, "get_by_email", AsyncMock(return_value=user)
        ),
        patch.object(auth_router.security, "verify_password", return_value=True),
    ):
        yield TestClient(app, base_url="http://testserver")


def _cookie_header(resp):
    return [
        v
        for k, v in resp.headers.items()
        if k.lower() == "set-cookie" and v.startswith("tm_refresh=")
    ]


def test_login_sets_an_httponly_strict_cookie_for_the_auth_path(client):
    r = client.post(
        "/api/v1/auth/login",
        data={"username": "lan@example.com", "password": "Right123"},
    )
    assert r.status_code == 200
    (cookie,) = _cookie_header(r)
    low = cookie.lower()
    assert (
        "httponly" in low
        and "samesite=strict" in low
        and "path=/api/v1/auth" in low
        and "max-age=" in low
    )
    assert cookie.split(";")[0].split("=", 1)[1] == r.json()["refresh_token"]


def test_refresh_with_the_cookie_only_and_the_old_one_is_refused(client):
    client.post(
        "/api/v1/auth/login",
        data={"username": "lan@example.com", "password": "Right123"},
    )
    first = client.cookies.get("tm_refresh")
    r = client.post("/api/v1/auth/refresh", json={})
    assert r.status_code == 200 and client.cookies.get("tm_refresh") != first  # rotated
    client.cookies.clear()
    client.cookies.set("tm_refresh", first, path="/api/v1/auth")
    assert client.post("/api/v1/auth/refresh").status_code == 401  # single use


def test_refresh_without_any_token(client):
    client.cookies.clear()
    assert client.post("/api/v1/auth/refresh").status_code == 401


def test_body_token_still_works_for_other_clients(client):
    tokens = client.post(
        "/api/v1/auth/login",
        data={"username": "lan@example.com", "password": "Right123"},
    ).json()
    client.cookies.clear()
    assert (
        client.post(
            "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
        ).status_code
        == 200
    )


def test_logout_revokes_and_clears_the_cookie(client):
    client.post(
        "/api/v1/auth/login",
        data={"username": "lan@example.com", "password": "Right123"},
    )
    token = client.cookies.get("tm_refresh")
    r = client.post("/api/v1/auth/logout")
    assert r.status_code == 200
    (cleared,) = _cookie_header(r)
    assert "max-age=0" in cleared.lower() or "expires=" in cleared.lower()
    client.cookies.set("tm_refresh", token, path="/api/v1/auth")
    assert client.post("/api/v1/auth/refresh").status_code == 401


def test_cookie_is_secure_in_production():
    with patch.object(auth_router.settings, "ENVIRONMENT", "production"):
        resp = MagicMock()
        auth_router._issue_tokens(SimpleNamespace(id=uuid.uuid4()), resp)
    assert resp.set_cookie.call_args.kwargs["secure"] is True
