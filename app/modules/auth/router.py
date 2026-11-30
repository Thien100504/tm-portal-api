import redis.asyncio as aioredis
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.models.user import User
from app.modules.auth import google, password_reset, schemas, security
from app.modules.auth.dependencies import (
    auth_unavailable,
    blacklist_token,
    issued_before_password_change,
    optional_oauth2_scheme,
    revoke_once,
)
from app.modules.auth.manager import user_manager

router = APIRouter()
settings = get_settings()

# BR-AUTH-05: failed sign-ins before an email is locked, for how long, and from
# how many tries left the page warns
MAX_FAILED_LOGINS = 5
LOCKOUT_SECONDS = 900
WARN_WHEN_LEFT = 2


def _locked(seconds_left: int) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_423_LOCKED,
        detail="auth.account_locked",
        headers={"Retry-After": str(max(int(seconds_left), 1))},
    )


def _issue_tokens(user: User) -> dict:
    return {
        "access_token": security.create_access_token(user.id),
        "refresh_token": security.create_refresh_token(user.id),
        "token_type": "bearer",
        "expires_in": settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    }


@router.post(
    "/register",
    response_model=schemas.UserResponse,
    status_code=status.HTTP_201_CREATED,
)
async def register(user_in: schemas.UserCreate, db: AsyncSession = Depends(get_db)):
    """
    Register a new account.
    """
    user = await user_manager.get_by_email(db, email=user_in.email)
    if user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="auth.email_exists",
        )
    user = await user_manager.create(db, obj_in=user_in)
    return user


@router.post("/login", response_model=schemas.TokenResponse)
async def login(
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: AsyncSession = Depends(get_db),
):
    """
    Sign in with email and password to get an access token and a refresh token.
    Uses form data (compatible with the OAuth2 flow of Swagger UI).
    Note: form_data.username is the email.

    BR-AUTH-05: after MAX_FAILED_LOGINS failed sign-ins in a row the email is
    locked for LOCKOUT_SECONDS. The page is told how many tries are left
    (X-Login-Attempts-Left, when few) and, once locked, for how long (Retry-After).
    Unknown emails are counted the same way, so this reveals no account.
    """
    email = form_data.username
    lockout_key = f"login:failed:{email}"

    # ── BR-AUTH-05: check the lockout before querying the DB ───────────
    try:
        r = aioredis.from_url(settings.REDIS_URL)
        attempts = await r.get(lockout_key)
        ttl = await r.ttl(lockout_key) if attempts else 0
        await r.aclose()
        if attempts and int(attempts) >= MAX_FAILED_LOGINS:
            raise _locked(ttl)
    except HTTPException:
        raise
    except Exception:
        # Redis down: the lockout cannot be checked. Production refuses sign-in
        # rather than allowing unlimited password guesses (AUTH_FAIL_CLOSED)
        if settings.AUTH_FAIL_CLOSED:
            raise auth_unavailable()

    user = await user_manager.get_by_email(db, email=email)
    # an account made through Google has no password until it sets one
    if (
        not user
        or not user.password_hash
        or not security.verify_password(form_data.password, user.password_hash)
    ):
        # ── Count the failed sign-in ─────────────────────────────────────
        failed = None
        try:
            r = aioredis.from_url(settings.REDIS_URL)
            # Atomic: SET NX EX for first attempt to avoid incr+expire race
            if await r.set(lockout_key, 1, nx=True, ex=LOCKOUT_SECONDS):
                failed = 1
            else:
                failed = int(await r.incr(lockout_key))
            if failed >= MAX_FAILED_LOGINS:
                # locked from now on, for the whole lockout time
                await r.expire(lockout_key, LOCKOUT_SECONDS)
            await r.aclose()
        except Exception:
            pass  # fail-open
        if failed is not None and failed >= MAX_FAILED_LOGINS:
            # this was the last try: say so now, not on the next one
            raise _locked(LOCKOUT_SECONDS)
        headers = {"WWW-Authenticate": "Bearer"}
        if failed is not None and MAX_FAILED_LOGINS - failed <= WARN_WHEN_LEFT:
            headers["X-Login-Attempts-Left"] = str(MAX_FAILED_LOGINS - failed)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="auth.invalid_credentials",
            headers=headers,
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="auth.inactive_user"
        )

    # ── Successful sign-in → reset the failure counter ────────────────
    try:
        r = aioredis.from_url(settings.REDIS_URL)
        await r.delete(lockout_key)
        await r.aclose()
    except Exception:
        pass  # fail-open

    return _issue_tokens(user)


@router.get("/providers", response_model=schemas.AuthProvidersResponse)
async def auth_providers():
    """
    Sign-in methods this server offers, for the login page. The Google client ID
    is public (the browser hands it to Google), so no sign-in is needed.
    """
    return {
        "google_client_id": settings.GOOGLE_CLIENT_ID or None,
        "password_reset": await password_reset.email_enabled(),
    }


async def verify_google_credential(credential: str) -> google.GoogleIdentity:
    """The Google identity in an ID token, or the matching HTTP error."""
    if not settings.GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=404, detail="auth.google_disabled")
    try:
        return await google.verify_id_token(credential, settings.GOOGLE_CLIENT_ID)
    except google.GoogleUnavailableError:
        raise HTTPException(status_code=503, detail="auth.google_unavailable")
    except google.GoogleTokenError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="auth.google_invalid_token"
        )


@router.post("/google", response_model=schemas.TokenResponse)
async def google_login(
    body: schemas.GoogleLoginRequest, db: AsyncSession = Depends(get_db)
):
    """
    Sign in or sign up with a Google ID token (Google Identity Services).

    - An account linked to this Google account signs in (either mode).
    - mode=signin, not linked: refused (auth.google_not_registered). An account
      made with email and password links Google from its profile first.
    - mode=signup, not linked: a new account (with its Personal Workspace) is
      created, with no password until the user sets one. Refused when Google has
      not verified the email, or when the email already has an account.
    """
    ident = await verify_google_credential(body.credential)

    user = await user_manager.get_by_google_sub(db, ident.sub)
    if user is None:
        if body.mode == "signin":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="auth.google_not_registered",
            )
        # the new account's email must provably belong to this Google account
        if not ident.email_verified:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="auth.google_email_unverified",
            )
        if await user_manager.get_by_email_ci(db, ident.email) is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="auth.google_email_registered",
            )
        name = (ident.name or ident.email.split("@")[0]).strip()[:100]
        user = await user_manager.create_from_google(
            db,
            email=ident.email,
            full_name=name if len(name) >= 2 else ident.email[:100],
            google_sub=ident.sub,
            avatar_url=ident.picture,
        )
    elif not user.avatar_url and ident.picture:
        # an account without a picture takes its Google one
        user.avatar_url = ident.picture
        await db.commit()

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="auth.inactive_user"
        )
    return _issue_tokens(user)


@router.post("/forgot-password", status_code=status.HTTP_202_ACCEPTED)
async def forgot_password(
    body: schemas.ForgotPasswordRequest, background_tasks: BackgroundTasks
):
    """
    Email a link to choose a new password (valid PASSWORD_RESET_MINUTES, single
    use). The answer is the same whether or not the email has an account, and the
    work happens after it, so nothing reveals which emails are registered.
    """
    if not await password_reset.email_enabled():
        raise HTTPException(status_code=404, detail="auth.password_reset_disabled")
    background_tasks.add_task(password_reset.request_reset, body.email, body.lang)
    return {"detail": "auth.reset_requested"}


@router.post("/reset-password")
async def reset_password(
    body: schemas.ResetPasswordRequest, db: AsyncSession = Depends(get_db)
):
    """Set a new password with the token from the email; every existing session
    of the account is signed out."""
    user_id = await password_reset.consume_token(body.token)
    user = await db.get(User, user_id) if user_id else None
    if user is None or not user.is_active:
        raise HTTPException(status_code=400, detail="auth.reset_token_invalid")
    await password_reset.set_new_password(db, user, body.password)
    return {"detail": "auth.password_reset_done"}


@router.post("/refresh", response_model=schemas.TokenResponse)
async def refresh_token(
    request: schemas.RefreshTokenRequest, db: AsyncSession = Depends(get_db)
):
    """
    Use the Refresh Token to obtain a new set of JWTs.
    """
    try:
        r = aioredis.from_url(settings.REDIS_URL)
        is_blacklisted = await r.exists(f"refresh_blacklist:{request.refresh_token}")
        await r.aclose()
    except Exception:
        if settings.AUTH_FAIL_CLOSED:
            raise auth_unavailable()
        is_blacklisted = False  # development: Redis down → allow refresh
    if is_blacklisted:
        raise HTTPException(status_code=401, detail="auth.invalid_token")

    payload = security.decode_token(request.refresh_token)
    if not payload or payload.get("type") != "refresh":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="auth.invalid_token",
        )

    user_id_str = payload.get("sub")
    if not user_id_str:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="auth.invalid_token",
        )

    from uuid import UUID

    try:
        user_id = UUID(user_id_str)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="auth.invalid_token"
        )

    user = await db.get(User, user_id)
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="auth.user_inactive",
        )
    if issued_before_password_change(payload, user):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="auth.invalid_token"
        )

    # Token rotation: a refresh token works once. Revoking it is atomic, so two
    # concurrent requests with the same token cannot both get new tokens.
    if not await revoke_once(request.refresh_token, payload):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="auth.invalid_token",
        )
    return _issue_tokens(user)


@router.post("/logout", status_code=status.HTTP_200_OK)
async def logout(
    body: schemas.LogoutRequest | None = None,
    token: str | None = Depends(optional_oauth2_scheme),
):
    """
    Log out — blacklist the current access token (if sent) and the refresh token
    (if sent in the body). Blacklisted tokens are rejected until they expire.
    """
    if token:
        payload = security.decode_token(token)
        if payload:
            await blacklist_token(token, payload)
    if body and body.refresh_token:
        refresh_payload = security.decode_token(body.refresh_token)
        if refresh_payload.get("type") == "refresh":
            await blacklist_token(body.refresh_token, refresh_payload)
    return {"detail": "auth.logged_out"}
