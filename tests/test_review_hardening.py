"""Hardening from the external review: production secrets, Redis failure policy,
WebSocket token out of the URL, notifications in worker.notify's own database."""

import importlib
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.security import OAuth2PasswordRequestForm
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import DEFAULT_SECRET_KEY, Settings
from app.modules.auth import dependencies as deps
from app.modules.notifications import service as notification_service
from app.modules.websocket import router as ws_router

auth_router = importlib.import_module("app.modules.auth.router")
GOOD = {
    "SECRET_KEY": "k" * 48,
    "INTERNAL_API_TOKEN": "t" * 32,
    "ADMIN_PASSWORD": "a-real-admin-pass",
}

# ── production refuses the example secrets ────────────────────────────


@pytest.mark.parametrize(
    "override",
    [
        {"SECRET_KEY": DEFAULT_SECRET_KEY},
        {"SECRET_KEY": "too-short"},
        {"INTERNAL_API_TOKEN": ""},
        {"ADMIN_PASSWORD": "Admin@123456"},
    ],
)
def test_production_refuses_weak_secrets(override):
    with pytest.raises(ValidationError) as exc:
        Settings(ENVIRONMENT="production", **{**GOOD, **override})
    assert "ENVIRONMENT=production" in str(exc.value)


def test_production_with_real_secrets_and_development_with_examples():
    Settings(ENVIRONMENT="production", **GOOD)
    Settings(
        ENVIRONMENT="development", SECRET_KEY=DEFAULT_SECRET_KEY, INTERNAL_API_TOKEN=""
    )


@pytest.mark.parametrize(
    "env, override, closed",
    [
        ("production", None, True),
        ("development", None, False),
        ("production", False, False),
        ("development", True, True),
    ],
)
def test_fail_closed_policy(env, override, closed):
    s = Settings(ENVIRONMENT=env, AUTH_REDIS_FAIL_CLOSED=override, **GOOD)
    assert s.AUTH_FAIL_CLOSED is closed


# ── Redis down: sign-in and refresh fail closed ──────────────────────


def _broken_redis():
    r = MagicMock()
    for name in ("get", "set", "incr", "expire", "delete", "exists", "ttl"):
        setattr(r, name, AsyncMock(side_effect=ConnectionError("down")))
    r.aclose = AsyncMock()
    return r


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", [True, False])
async def test_login_while_redis_is_down(closed):
    user = SimpleNamespace(id=uuid.uuid4(), password_hash="h", is_active=True)
    form = OAuth2PasswordRequestForm(username="lan@example.com", password="Right123")
    with (
        patch.object(auth_router, "redis_client", return_value=_broken_redis()),
        patch.object(
            auth_router.user_manager, "get_by_email", AsyncMock(return_value=user)
        ),
        patch.object(auth_router.security, "verify_password", return_value=True),
        patch.object(
            type(auth_router.settings), "AUTH_FAIL_CLOSED", property(lambda s: closed)
        ),
    ):
        if closed:
            with pytest.raises(HTTPException) as exc:
                await auth_router.login(form_data=form, db=MagicMock())
            assert (exc.value.status_code, exc.value.detail) == (
                503,
                "auth.temporarily_unavailable",
            )
        else:
            tokens = await auth_router.login(form_data=form, db=MagicMock())
            assert tokens["token_type"] == "bearer"


@pytest.mark.asyncio
async def test_refresh_while_redis_is_down_is_refused_in_production():
    with (
        patch.object(auth_router, "redis_client", return_value=_broken_redis()),
        patch.object(
            type(auth_router.settings), "AUTH_FAIL_CLOSED", property(lambda s: True)
        ),
    ):
        with pytest.raises(HTTPException) as exc:
            await auth_router.refresh_token(
                SimpleNamespace(refresh_token="x" * 40), db=MagicMock()
            )
    assert exc.value.status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize("closed, expected", [(True, 503), (False, True)])
async def test_single_use_refresh_token_while_redis_is_down(closed, expected):
    payload = {"exp": 9_999_999_999}
    settings = SimpleNamespace(REDIS_URL="redis://x", AUTH_FAIL_CLOSED=closed)
    with (
        patch.object(deps, "redis_client", return_value=_broken_redis()),
        patch.object(deps, "get_settings", return_value=settings),
    ):
        if expected == 503:
            with pytest.raises(HTTPException) as exc:
                await deps.revoke_once("tok", payload)
            assert exc.value.status_code == 503
        else:
            assert await deps.revoke_once("tok", payload) is True


# ── WebSocket: token in the first message ─────────────────────────────


@pytest.fixture
def ws_app():
    app = FastAPI()
    app.include_router(ws_router.router, prefix="/ws")
    user = SimpleNamespace(id=uuid.uuid4())

    async def fake_user(token, db):
        if token != "good":
            raise ValueError("bad token")
        return user

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=MagicMock())
    session.__aexit__ = AsyncMock(return_value=False)
    with (
        patch.object(ws_router, "get_current_user_from_token", fake_user),
        patch.object(ws_router, "AsyncSessionLocal", return_value=session),
        patch.object(ws_router.manager, "disconnect"),
    ):
        yield TestClient(app)


def test_ws_authenticates_with_the_first_message(ws_app):
    with ws_app.websocket_connect("/ws/global") as ws:
        ws.send_text(json.dumps({"type": "auth", "token": "good"}))
        ws.send_text("ping")
        assert ws.receive_text() == "pong"


def test_ws_closes_on_a_bad_first_message(ws_app):
    with ws_app.websocket_connect("/ws/global") as ws:
        ws.send_text(json.dumps({"type": "auth", "token": "bad"}))
        msg = ws.receive()
    assert msg["type"] == "websocket.close" and msg["code"] == 1008


def test_ws_query_token_is_no_longer_accepted(ws_app):
    """?token= would put the token in access logs: only the first message counts."""
    with ws_app.websocket_connect("/ws/global?token=good") as ws:
        ws.send_text("ping")
        msg = ws.receive()
    assert msg["type"] == "websocket.close" and msg["code"] == 1008


# ── notifications live in worker.notify's own database ────────────────


@pytest.mark.asyncio
async def test_delete_for_project_calls_worker_notify():
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.delete = AsyncMock(return_value=MagicMock(raise_for_status=MagicMock()))
    pid = uuid.uuid4()
    with patch.object(notification_service.httpx, "AsyncClient", return_value=client):
        await notification_service.delete_for_project(pid)
    url = client.delete.await_args.args[0]
    assert url.endswith("/internal/notifications")
    assert client.delete.await_args.kwargs["params"] == {"project_id": str(pid)}


@pytest.mark.asyncio
async def test_delete_for_project_never_breaks_the_caller():
    with patch.object(
        notification_service.httpx, "AsyncClient", side_effect=ConnectionError("down")
    ):
        await notification_service.delete_for_project(uuid.uuid4())


def test_user_has_no_notifications_relationship_any_more():
    from app.models.user import User

    assert "notifications" not in User.__mapper__.relationships
