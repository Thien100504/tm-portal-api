"""Forgot password: single-use email link, no account enumeration, sessions signed out."""

import importlib
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.modules.auth import password_reset as pr
from app.modules.auth.dependencies import issued_before_password_change
from app.modules.auth.schemas import ForgotPasswordRequest, ResetPasswordRequest

auth_router = importlib.import_module("app.modules.auth.router")
APP_URL = "https://tm.example.com"


class FakeRedis:
    def __init__(self):
        self.data = {}

    async def incr(self, key):
        self.data[key] = int(self.data.get(key, 0)) + 1
        return self.data[key]

    async def expire(self, key, seconds):
        pass

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ex=None):
        self.data[key] = value

    async def delete(self, key):
        self.data.pop(key, None)

    async def getdel(self, key):
        return self.data.pop(key, None)

    async def aclose(self):
        pass


class FakeNotify:
    """httpx.AsyncClient stand-in: records the emails worker.notify is asked to send."""

    sent: list = []
    configured = True

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, headers=None, json=None):
        FakeNotify.sent.append({"url": url, **json})
        return SimpleNamespace(status_code=200)

    async def get(self, url, headers=None):
        return SimpleNamespace(
            status_code=200, json=lambda: {"configured": FakeNotify.configured}
        )


def _user(**kw):
    data = {
        "id": uuid.uuid4(),
        "email": "lan@example.com",
        "full_name": "Lan Nguyen",
        "is_active": True,
        "google_sub": None,
        "password_hash": "old",
        "password_changed_at": None,
    }
    data.update(kw)
    return SimpleNamespace(**data)


@pytest.fixture
def env():
    redis = FakeRedis()
    FakeNotify.sent = []
    FakeNotify.configured = True
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=MagicMock())
    session.__aexit__ = AsyncMock(return_value=False)
    lookup = AsyncMock(return_value=_user())
    with (
        patch.object(pr.aioredis, "from_url", return_value=redis),
        patch.object(pr.httpx, "AsyncClient", FakeNotify),
        patch.object(pr, "AsyncSessionLocal", return_value=session),
        patch.object(pr.user_manager, "get_by_email_ci", lookup),
        patch.object(pr.settings, "PUBLIC_APP_URL", APP_URL),
    ):
        pr._status_cache.update(at=None, value=False)
        yield SimpleNamespace(redis=redis, lookup=lookup)


def _token_from(mail):
    return mail["text"].split("token=")[1].split()[0]


# ── request ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_link_is_emailed_and_only_its_hash_is_stored(env):
    await pr.request_reset("Lan@Example.com", "vi")
    [mail] = FakeNotify.sent
    assert mail["url"].endswith("/internal/send-email")
    assert mail["to"] == "lan@example.com"
    assert mail["subject"] == "Đặt lại mật khẩu TaskManager"
    token = _token_from(mail)
    assert f"{APP_URL}/reset-password?token={token}" in mail["text"]
    assert token not in str(env.redis.data)  # only a hash is kept
    assert pr._token_key(token) in env.redis.data


@pytest.mark.asyncio
@pytest.mark.parametrize("user", [None, "inactive"])
async def test_no_email_for_unknown_or_disabled_accounts(env, user):
    env.lookup.return_value = _user(is_active=False) if user else None
    await pr.request_reset("nobody@example.com")
    assert FakeNotify.sent == []
    assert not [
        k for k in env.redis.data if k.startswith("pwreset:") and "rate" not in k
    ]


@pytest.mark.asyncio
async def test_at_most_three_emails_an_hour(env):
    for _ in range(5):
        await pr.request_reset("lan@example.com")
    assert len(FakeNotify.sent) == pr.MAX_REQUESTS_PER_HOUR


@pytest.mark.asyncio
async def test_a_new_request_replaces_the_previous_link(env):
    await pr.request_reset("lan@example.com")
    await pr.request_reset("lan@example.com")
    first, second = (_token_from(m) for m in FakeNotify.sent)
    assert await pr.consume_token(first) is None
    assert await pr.consume_token(second) is not None


@pytest.mark.asyncio
async def test_the_link_works_once(env):
    await pr.request_reset("lan@example.com")
    token = _token_from(FakeNotify.sent[0])
    assert await pr.consume_token(token) == env.lookup.return_value.id
    assert await pr.consume_token(token) is None


def test_email_text_is_escaped_and_mentions_google():
    user = _user(full_name="<b>Lan</b>", google_sub="g-1")
    subject, body_html, text = pr._email_body(
        user, f"{APP_URL}/reset-password?token=abc", "en"
    )
    assert subject == "Reset your TaskManager password"
    assert "<b>Lan</b>" not in body_html and "&lt;b&gt;Lan&lt;/b&gt;" in body_html
    assert "Sign in with Google" in text
    assert 'href="https://tm.example.com/reset-password?token=abc"' in body_html


# ── is it on? ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_email_enabled_needs_the_public_url_and_smtp(env):
    assert await pr.email_enabled() is True
    with patch.object(pr.settings, "PUBLIC_APP_URL", ""):
        assert await pr.email_enabled() is False
    FakeNotify.configured = False
    pr._status_cache.update(at=None, value=False)
    assert await pr.email_enabled() is False


@pytest.mark.asyncio
async def test_forgot_password_answers_the_same_and_works_afterwards():
    tasks = MagicMock()
    with patch.object(
        auth_router.password_reset, "email_enabled", AsyncMock(return_value=True)
    ):
        out = await auth_router.forgot_password(
            ForgotPasswordRequest(email="anyone@example.com", lang="en"), tasks
        )
    assert out == {"detail": "auth.reset_requested"}
    tasks.add_task.assert_called_once_with(
        auth_router.password_reset.request_reset, "anyone@example.com", "en"
    )


@pytest.mark.asyncio
async def test_forgot_password_off():
    with patch.object(
        auth_router.password_reset, "email_enabled", AsyncMock(return_value=False)
    ):
        with pytest.raises(HTTPException) as exc:
            await auth_router.forgot_password(
                ForgotPasswordRequest(email="a@example.com"), MagicMock()
            )
    assert (exc.value.status_code, exc.value.detail) == (
        404,
        "auth.password_reset_disabled",
    )


# ── reset ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reset_with_a_bad_token():
    with patch.object(
        auth_router.password_reset, "consume_token", AsyncMock(return_value=None)
    ):
        with pytest.raises(HTTPException) as exc:
            await auth_router.reset_password(
                ResetPasswordRequest(token="x" * 40, password="NewPass123"),
                db=MagicMock(),
            )
    assert (exc.value.status_code, exc.value.detail) == (
        400,
        "auth.reset_token_invalid",
    )


@pytest.mark.asyncio
async def test_reset_sets_the_password_and_signs_out_sessions(env):
    user = _user()
    db = MagicMock(commit=AsyncMock())
    db.get = AsyncMock(return_value=user)
    env.redis.data["login:failed:lan@example.com"] = 5
    with patch.object(
        auth_router.password_reset, "consume_token", AsyncMock(return_value=user.id)
    ):
        out = await auth_router.reset_password(
            ResetPasswordRequest(token="x" * 40, password="NewPass123"), db=db
        )
    assert out == {"detail": "auth.password_reset_done"}
    assert user.password_hash != "old" and user.password_changed_at is not None
    assert "login:failed:lan@example.com" not in env.redis.data  # lockout lifted
    # a token issued before the reset no longer works, a new one does
    before = (user.password_changed_at - timedelta(minutes=5)).timestamp()
    assert issued_before_password_change({"iat": before}, user) is True
    after = (user.password_changed_at + timedelta(seconds=1)).timestamp()
    assert issued_before_password_change({"iat": after}, user) is False


def test_tokens_of_accounts_never_reset_stay_valid():
    assert issued_before_password_change({"iat": 1}, _user()) is False
    changed = _user(password_changed_at=datetime(2026, 11, 30, tzinfo=UTC))
    assert issued_before_password_change({}, changed) is False


def test_the_new_password_follows_the_rules():
    with pytest.raises(ValidationError):
        ResetPasswordRequest(token="x" * 40, password="weakpass")


@pytest.mark.asyncio
async def test_first_check_right_after_boot_asks_worker_notify(env):
    # time.monotonic() is small on a machine that just started: the empty cache
    # must not count as a fresh "off"
    with patch.object(pr.time, "monotonic", return_value=5.0):
        assert await pr.email_enabled() is True
