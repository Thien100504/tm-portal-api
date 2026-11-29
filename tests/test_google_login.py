"""Sign in with Google: ID token checks, account linking/creation, providers."""

import importlib
import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from fastapi.security import OAuth2PasswordRequestForm

from app.modules.auth import google
from app.modules.auth.schemas import (
    GoogleCredential,
    GoogleLoginRequest,
    MeResponse,
)

auth_router = importlib.import_module("app.modules.auth.router")
CLIENT_ID = "123-test.apps.googleusercontent.com"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _token(key=KEY, **over):
    now = int(time.time())
    claims = {
        "iss": "https://accounts.google.com",
        "aud": CLIENT_ID,
        "sub": "google-sub-1",
        "email": "Lan@Example.com",
        "email_verified": True,
        "name": "Lan Nguyen",
        "picture": "https://lh3.googleusercontent.com/a/x",
        "iat": now,
        "exp": now + 600,
    }
    claims.update(over)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "k1"})


@pytest.fixture
def google_keys():
    """Google's key endpoint replaced by the test key pair."""
    signing = SimpleNamespace(key=KEY.public_key())
    with patch.object(google._jwks, "get_signing_key_from_jwt", return_value=signing):
        yield


# ── verify_id_token ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_valid_token_gives_identity(google_keys):
    ident = await google.verify_id_token(_token(), CLIENT_ID)
    assert ident.sub == "google-sub-1"
    assert ident.email == "lan@example.com"  # normalised
    assert ident.email_verified is True
    assert ident.name == "Lan Nguyen"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claims",
    [
        {"aud": "someone-elses-app.apps.googleusercontent.com"},
        {"iss": "https://evil.example.com"},
        {"exp": int(time.time()) - 3600},
        {"email": None},
        {"sub": None},
    ],
    ids=["other-app", "other-issuer", "expired", "no-email", "no-sub"],
)
async def test_bad_tokens_are_refused(google_keys, claims):
    with pytest.raises(google.GoogleTokenError):
        await google.verify_id_token(_token(**claims), CLIENT_ID)


@pytest.mark.asyncio
async def test_token_signed_by_another_key_is_refused(google_keys):
    with pytest.raises(google.GoogleTokenError):
        await google.verify_id_token(_token(key=OTHER_KEY), CLIENT_ID)


@pytest.mark.asyncio
async def test_hs256_token_is_refused(google_keys):
    forged = jwt.encode({"sub": "x", "aud": CLIENT_ID}, "s" * 32, algorithm="HS256")
    with pytest.raises(google.GoogleTokenError):
        await google.verify_id_token(forged, CLIENT_ID)


@pytest.mark.asyncio
async def test_unverified_email_flag():
    signing = SimpleNamespace(key=KEY.public_key())
    with patch.object(google._jwks, "get_signing_key_from_jwt", return_value=signing):
        ident = await google.verify_id_token(_token(email_verified=False), CLIENT_ID)
    assert ident.email_verified is False


@pytest.mark.asyncio
async def test_google_keys_unreachable():
    err = jwt.PyJWKClientConnectionError("down")
    with patch.object(google._jwks, "get_signing_key_from_jwt", side_effect=err):
        with pytest.raises(google.GoogleUnavailableError):
            await google.verify_id_token(_token(), CLIENT_ID)


# ── POST /auth/google ─────────────────────────────────────────────────


def _ident(**over):
    data = {
        "sub": "google-sub-1",
        "email": "lan@example.com",
        "email_verified": True,
        "name": "Lan Nguyen",
        "picture": "https://lh3.googleusercontent.com/a/x",
    }
    data.update(over)
    return google.GoogleIdentity(**data)


def _user(**kw):
    data = {
        "id": uuid.uuid4(),
        "is_active": True,
        "google_sub": None,
        "avatar_url": None,
        "password_hash": "hash",
    }
    data.update(kw)
    return SimpleNamespace(**data)


class Env:
    """Patches settings, the token check and the user lookups of the router."""

    def __init__(self, ident=None, by_sub=None, by_email=None, error=None):
        self.db = MagicMock()
        self.db.commit = AsyncMock()
        self.created = None
        verify = AsyncMock(return_value=ident or _ident(), side_effect=error)

        async def create_from_google(db, **kw):
            self.created = kw
            return _user(google_sub=kw["google_sub"], password_hash=None)

        self.patches = [
            patch.object(auth_router.settings, "GOOGLE_CLIENT_ID", CLIENT_ID),
            patch.object(auth_router.google, "verify_id_token", verify),
            patch.object(
                auth_router.user_manager,
                "get_by_google_sub",
                AsyncMock(return_value=by_sub),
            ),
            patch.object(
                auth_router.user_manager,
                "get_by_email_ci",
                AsyncMock(return_value=by_email),
            ),
            patch.object(
                auth_router.user_manager, "create_from_google", create_from_google
            ),
        ]

    async def call(self, mode="signin"):
        for p in self.patches:
            p.start()
        try:
            body = GoogleLoginRequest(credential="x" * 40, mode=mode)
            return await auth_router.google_login(body, db=self.db)
        finally:
            for p in self.patches:
                p.stop()


def _claims(tokens):
    return jwt.decode(tokens["access_token"], options={"verify_signature": False})


def _err(exc):
    return exc.value.status_code, exc.value.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["signin", "signup"])
async def test_linked_account_signs_in_in_either_mode(mode):
    user = _user(google_sub="google-sub-1", avatar_url="https://example.com/me.png")
    env = Env(by_sub=user)
    tokens = await env.call(mode)
    assert _claims(tokens)["sub"] == str(user.id)
    assert env.created is None
    env.db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_linked_account_without_picture_takes_googles():
    user = _user(google_sub="google-sub-1")
    env = Env(by_sub=user)
    await env.call()
    assert user.avatar_url == "https://lh3.googleusercontent.com/a/x"
    env.db.commit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("by_email", [False, True])
async def test_sign_in_needs_a_google_registered_account(by_email):
    # also an email+password account with the same email: it must link first
    user = _user() if by_email else None
    env = Env(by_email=user)
    with pytest.raises(HTTPException) as exc:
        await env.call("signin")
    assert _err(exc) == (404, "auth.google_not_registered")
    assert env.created is None
    assert user is None or user.google_sub is None


@pytest.mark.asyncio
async def test_sign_up_creates_the_account():
    env = Env()
    tokens = await env.call("signup")
    assert tokens["token_type"] == "bearer"
    assert env.created == {
        "email": "lan@example.com",
        "full_name": "Lan Nguyen",
        "google_sub": "google-sub-1",
        "avatar_url": "https://lh3.googleusercontent.com/a/x",
    }


@pytest.mark.asyncio
async def test_sign_up_without_name_uses_email():
    env = Env(ident=_ident(name=None, email="x@example.com"))
    await env.call("signup")
    # "x" is too short for a name: the whole address is used
    assert env.created["full_name"] == "x@example.com"


@pytest.mark.asyncio
async def test_sign_up_refused_when_the_email_has_an_account():
    user = _user()
    env = Env(by_email=user)
    with pytest.raises(HTTPException) as exc:
        await env.call("signup")
    assert _err(exc) == (409, "auth.google_email_registered")
    assert env.created is None
    assert user.google_sub is None  # never linked silently


@pytest.mark.asyncio
async def test_sign_up_needs_a_verified_email():
    env = Env(ident=_ident(email_verified=False))
    with pytest.raises(HTTPException) as exc:
        await env.call("signup")
    assert _err(exc) == (400, "auth.google_email_unverified")
    assert env.created is None


@pytest.mark.asyncio
async def test_inactive_linked_account_is_refused():
    env = Env(by_sub=_user(is_active=False, google_sub="google-sub-1"))
    with pytest.raises(HTTPException) as exc:
        await env.call()
    assert _err(exc) == (403, "auth.inactive_user")


def test_mode_defaults_to_signin_and_is_checked():
    assert GoogleLoginRequest(credential="x" * 40).mode == "signin"
    with pytest.raises(ValueError):
        GoogleLoginRequest(credential="x" * 40, mode="link")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error, code, detail",
    [
        (google.GoogleTokenError(), 401, "auth.google_invalid_token"),
        (google.GoogleUnavailableError(), 503, "auth.google_unavailable"),
    ],
)
async def test_token_errors(error, code, detail):
    with pytest.raises(HTTPException) as exc:
        await Env(error=error).call()
    assert (exc.value.status_code, exc.value.detail) == (code, detail)


@pytest.mark.asyncio
async def test_google_sign_in_off_without_client_id():
    with patch.object(auth_router.settings, "GOOGLE_CLIENT_ID", ""):
        with pytest.raises(HTTPException) as exc:
            await auth_router.google_login(
                GoogleLoginRequest(credential="x" * 40), db=MagicMock()
            )
    assert (exc.value.status_code, exc.value.detail) == (404, "auth.google_disabled")


# ── providers, password sign-in, profile ──────────────────────────────


@pytest.mark.asyncio
async def test_providers():
    reset_on = AsyncMock(return_value=True)
    with patch.object(auth_router.password_reset, "email_enabled", reset_on):
        with patch.object(auth_router.settings, "GOOGLE_CLIENT_ID", CLIENT_ID):
            assert await auth_router.auth_providers() == {
                "google_client_id": CLIENT_ID,
                "password_reset": True,
            }
        with patch.object(auth_router.settings, "GOOGLE_CLIENT_ID", ""):
            assert (await auth_router.auth_providers())["google_client_id"] is None


@pytest.mark.asyncio
async def test_password_sign_in_refused_for_google_only_account():
    user = _user(password_hash=None)
    form = OAuth2PasswordRequestForm(username="lan@example.com", password="Whatever1")
    redis = MagicMock(
        get=AsyncMock(return_value=None), set=AsyncMock(), aclose=AsyncMock()
    )
    with (
        patch.object(auth_router.aioredis, "from_url", return_value=redis),
        patch.object(
            auth_router.user_manager, "get_by_email", AsyncMock(return_value=user)
        ),
    ):
        with pytest.raises(HTTPException) as exc:
            await auth_router.login(form_data=form, db=MagicMock())
    assert (exc.value.status_code, exc.value.detail) == (
        401,
        "auth.invalid_credentials",
    )


def test_me_response_tells_sign_in_methods():
    from app.models.user import User

    google_only = User(
        id=uuid.uuid4(),
        email="lan@example.com",
        full_name="Lan Nguyen",
        system_role="user",
        is_active=True,
        password_hash=None,
        google_sub="google-sub-1",
    )
    me = MeResponse.model_validate(google_only)
    assert (me.has_password, me.google_linked) == (False, True)
    google_only.password_hash = "hash"
    google_only.google_sub = None
    me = MeResponse.model_validate(google_only)
    assert (me.has_password, me.google_linked) == (True, False)
    # the hash itself is never part of the response
    assert "password_hash" not in me.model_dump()


# ── link / unlink from the profile ────────────────────────────────────

users_router = importlib.import_module("app.modules.users.router")


async def _link(user, ident=None, owner=None, error=None):
    db = MagicMock(commit=AsyncMock(), refresh=AsyncMock())
    verify = AsyncMock(return_value=ident or _ident(), side_effect=error)
    patches = [
        patch.object(auth_router.settings, "GOOGLE_CLIENT_ID", CLIENT_ID),
        patch.object(auth_router.google, "verify_id_token", verify),
        patch.object(
            users_router.user_manager,
            "get_by_google_sub",
            AsyncMock(return_value=owner),
        ),
    ]
    for p in patches:
        p.start()
    try:
        body = GoogleCredential(credential="x" * 40)
        return db, await users_router.link_google(body, db=db, current_user=user)
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_link_google_to_a_password_account():
    user = _user()
    db, out = await _link(user)
    assert out is user and user.google_sub == "google-sub-1"
    assert user.avatar_url == "https://lh3.googleusercontent.com/a/x"
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_link_keeps_own_avatar_and_allows_another_email():
    user = _user(avatar_url="https://example.com/me.png")
    await _link(user, ident=_ident(email="other@gmail.com", email_verified=False))
    assert user.google_sub == "google-sub-1"
    assert user.avatar_url == "https://example.com/me.png"


@pytest.mark.asyncio
async def test_link_same_google_again_is_a_no_op():
    user = _user(google_sub="google-sub-1")
    db, out = await _link(user)
    assert out is user
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user_sub, owned, detail",
    [
        ("another-sub", False, "auth.google_account_mismatch"),
        (None, True, "auth.google_already_linked"),
    ],
)
async def test_link_conflicts(user_sub, owned, detail):
    user = _user(google_sub=user_sub)
    with pytest.raises(HTTPException) as exc:
        await _link(user, owner=_user() if owned else None)
    assert _err(exc) == (409, detail)
    assert user.google_sub == user_sub


@pytest.mark.asyncio
async def test_link_with_a_bad_token():
    with pytest.raises(HTTPException) as exc:
        await _link(_user(), error=google.GoogleTokenError())
    assert _err(exc) == (401, "auth.google_invalid_token")


@pytest.mark.asyncio
async def test_unlink_google():
    user = _user(google_sub="google-sub-1")
    db = MagicMock(commit=AsyncMock(), refresh=AsyncMock())
    out = await users_router.unlink_google(db=db, current_user=user)
    assert out is user and user.google_sub is None


@pytest.mark.asyncio
async def test_unlink_needs_a_password():
    user = _user(google_sub="google-sub-1", password_hash=None)
    with pytest.raises(HTTPException) as exc:
        await users_router.unlink_google(db=MagicMock(), current_user=user)
    assert _err(exc) == (400, "auth.google_unlink_needs_password")
    assert user.google_sub == "google-sub-1"
