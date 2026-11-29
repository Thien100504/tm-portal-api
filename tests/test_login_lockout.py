"""BR-AUTH-05: failed sign-ins warn before the lock, lock on the 5th, and say for how long."""

import importlib
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.security import OAuth2PasswordRequestForm

auth_router = importlib.import_module("app.modules.auth.router")
EMAIL = "lan@example.com"


class FakeRedis:
    """The few Redis commands the login uses, with TTLs counted in seconds."""

    def __init__(self):
        self.data, self.ttls = {}, {}

    async def get(self, key):
        return self.data.get(key)

    async def ttl(self, key):
        return self.ttls.get(key, -2)

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.data:
            return None
        self.data[key], self.ttls[key] = value, ex
        return True

    async def incr(self, key):
        self.data[key] = int(self.data[key]) + 1
        return self.data[key]

    async def expire(self, key, seconds):
        self.ttls[key] = seconds

    async def delete(self, key):
        self.data.pop(key, None)
        self.ttls.pop(key, None)

    async def aclose(self):
        pass


def _user():
    return SimpleNamespace(id=uuid.uuid4(), password_hash="hash", is_active=True)


async def _login(redis, password_ok=False, user=True):
    form = OAuth2PasswordRequestForm(username=EMAIL, password="Whatever1")
    with (
        patch.object(auth_router.aioredis, "from_url", return_value=redis),
        patch.object(
            auth_router.user_manager,
            "get_by_email",
            AsyncMock(return_value=_user() if user else None),
        ),
        patch.object(auth_router.security, "verify_password", return_value=password_ok),
    ):
        return await auth_router.login(form_data=form, db=MagicMock())


async def _fail(redis, **kw):
    with pytest.raises(HTTPException) as exc:
        await _login(redis, **kw)
    return exc.value


@pytest.mark.asyncio
async def test_warns_before_locking_and_locks_on_the_fifth_try():
    redis = FakeRedis()
    seen = [await _fail(redis) for _ in range(5)]
    # tries 1-2: plain "wrong email or password"
    for e in seen[:2]:
        assert (e.status_code, e.detail) == (401, "auth.invalid_credentials")
        assert "X-Login-Attempts-Left" not in e.headers
    # tries 3-4: how many are left
    assert [e.headers["X-Login-Attempts-Left"] for e in seen[2:4]] == ["2", "1"]
    # try 5: locked now, for the whole lockout time (not on the next try)
    assert (seen[4].status_code, seen[4].detail) == (423, "auth.account_locked")
    assert seen[4].headers["Retry-After"] == str(auth_router.LOCKOUT_SECONDS)
    assert redis.ttls[f"login:failed:{EMAIL}"] == auth_router.LOCKOUT_SECONDS


@pytest.mark.asyncio
async def test_a_locked_email_is_refused_even_with_the_right_password():
    redis = FakeRedis()
    for _ in range(5):
        await _fail(redis)
    redis.ttls[f"login:failed:{EMAIL}"] = 312  # time passes
    e = await _fail(redis, password_ok=True)
    assert (e.status_code, e.headers["Retry-After"]) == (423, "312")


@pytest.mark.asyncio
async def test_success_resets_the_count():
    redis = FakeRedis()
    for _ in range(3):
        await _fail(redis)
    tokens = await _login(redis, password_ok=True)
    assert tokens["token_type"] == "bearer"
    assert f"login:failed:{EMAIL}" not in redis.data
    e = await _fail(redis)
    assert "X-Login-Attempts-Left" not in e.headers


@pytest.mark.asyncio
async def test_unknown_email_is_counted_the_same_way():
    # same answers whether or not the account exists: nothing is revealed
    redis = FakeRedis()
    seen = [await _fail(redis, user=False) for _ in range(5)]
    assert [e.status_code for e in seen] == [401, 401, 401, 401, 423]
    assert seen[3].headers["X-Login-Attempts-Left"] == "1"


@pytest.mark.asyncio
async def test_redis_down_still_signs_in_and_refuses_plainly():
    broken = MagicMock()
    broken.get = AsyncMock(side_effect=ConnectionError("down"))
    broken.set = AsyncMock(side_effect=ConnectionError("down"))
    broken.delete = AsyncMock(side_effect=ConnectionError("down"))
    broken.aclose = AsyncMock()
    e = await _fail(broken)
    assert (e.status_code, e.detail) == (401, "auth.invalid_credentials")
    assert "X-Login-Attempts-Left" not in e.headers
    assert (await _login(broken, password_ok=True))["token_type"] == "bearer"
