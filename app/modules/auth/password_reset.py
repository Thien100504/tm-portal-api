"""Forgot password: a single-use link sent by email, valid PASSWORD_RESET_MINUTES.

- The answer to a request never says whether the email has an account.
- Only a hash of the token is stored (Redis), so a leaked Redis dump holds no
  usable link; a new request replaces the previous link.
- The link is built from PUBLIC_APP_URL, never from the request, so a forged
  Host or Origin header cannot send someone a link to another site.
- The email itself is sent by worker.notify, which owns the SMTP settings.
"""

import hashlib
import html
import logging
import secrets
import time
from datetime import UTC, datetime
from uuid import UUID

import httpx
import redis.asyncio as aioredis
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import AsyncSessionLocal
from app.models.user import User
from app.modules.auth.manager import user_manager
from app.modules.auth.security import get_password_hash

logger = logging.getLogger(__name__)
settings = get_settings()

# requests per email per hour, beyond which no more emails are sent (silently)
MAX_REQUESTS_PER_HOUR = 3
_STATUS_TTL = 60  # seconds the "can the server send emails" answer is cached
# "at" is None until the first check (time.monotonic() starts near 0 after a boot)
_status_cache: dict[str, float | bool | None] = {"at": None, "value": False}


def _token_key(token: str) -> str:
    return "pwreset:" + hashlib.sha256(token.encode()).hexdigest()


def _notify_headers() -> dict[str, str]:
    token = settings.INTERNAL_API_TOKEN
    return {"X-Internal-Token": token} if token else {}


async def email_enabled() -> bool:
    """True when links can be built (PUBLIC_APP_URL) and worker.notify has SMTP."""
    if not settings.PUBLIC_APP_URL:
        return False
    now = time.monotonic()
    checked_at = _status_cache["at"]
    if checked_at is not None and now - float(checked_at) < _STATUS_TTL:
        return bool(_status_cache["value"])
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.get(
                f"{settings.NOTIFICATION_SERVICE_URL}/internal/email/status",
                headers=_notify_headers(),
            )
        value = r.status_code == 200 and bool(r.json().get("configured"))
    except Exception:
        value = False
    _status_cache.update(at=now, value=value)
    return value


def _email_body(user: User, link: str, lang: str) -> tuple[str, str, str]:
    """(subject, html, text) of the reset email in the user's language."""
    name = user.full_name or user.email
    minutes = settings.PASSWORD_RESET_MINUTES
    google = bool(getattr(user, "google_sub", None))
    if lang == "en":
        subject = "Reset your TaskManager password"
        lines = [
            f"Hi {name},",
            "Someone (hopefully you) asked to reset the password of your TaskManager account.",
            f"Open this link within {minutes} minutes to choose a new password:",
            link,
            "The link works once. If you did not ask for this, ignore this email: your password stays the same.",
        ]
        if google:
            lines.insert(
                4,
                'This account is linked to Google: you can also just use "Sign in with Google".',
            )
    else:
        subject = "Đặt lại mật khẩu TaskManager"
        lines = [
            f"Chào {name},",
            "Có người (hy vọng là bạn) vừa yêu cầu đặt lại mật khẩu tài khoản TaskManager của bạn.",
            f"Mở link này trong vòng {minutes} phút để đặt mật khẩu mới:",
            link,
            "Link chỉ dùng được một lần. Nếu bạn không yêu cầu, hãy bỏ qua email này: mật khẩu vẫn giữ nguyên.",
        ]
        if google:
            lines.insert(
                4,
                'Tài khoản này đã liên kết Google: bạn cũng có thể bấm "Đăng nhập bằng Google".',
            )
    text = "\n\n".join(lines)
    esc = [html.escape(x) for x in lines]
    link_html = f'<p><a href="{html.escape(link, quote=True)}" style="display:inline-block;padding:10px 16px;background:#7c6cf2;color:#fff;border-radius:8px;text-decoration:none">{"Đặt mật khẩu mới" if lang != "en" else "Choose a new password"}</a></p>'
    body = (
        "".join(f"<p>{x}</p>" for x in esc[:3])
        + link_html
        + "".join(f"<p>{x}</p>" for x in esc[4:])
    )
    return (
        subject,
        f'<div style="font-family:Arial,sans-serif;font-size:14px;line-height:1.5">{body}</div>',
        text,
    )


async def request_reset(email: str, lang: str = "vi") -> None:
    """Send a reset link if the email belongs to an active account. Runs after the
    response (background task), so timing does not reveal whether it exists."""
    email = email.strip().lower()
    try:
        r = aioredis.from_url(settings.REDIS_URL)
        try:
            rate_key = f"pwreset:rate:{email}"
            count = await r.incr(rate_key)
            if count == 1:
                await r.expire(rate_key, 3600)
            if count > MAX_REQUESTS_PER_HOUR:
                logger.info("password reset: rate limit reached for an email")
                return
            async with AsyncSessionLocal() as db:
                user = await user_manager.get_by_email_ci(db, email)
            if user is None or not user.is_active:
                return
            token = secrets.token_urlsafe(32)
            ttl = settings.PASSWORD_RESET_MINUTES * 60
            # only the newest link works
            previous = await r.get(f"pwreset:user:{user.id}")
            if previous:
                await r.delete(previous)
            await r.set(_token_key(token), str(user.id), ex=ttl)
            await r.set(f"pwreset:user:{user.id}", _token_key(token), ex=ttl)
        finally:
            await r.aclose()
    except Exception:
        logger.exception("password reset: could not create the link")
        return

    link = f"{settings.PUBLIC_APP_URL.rstrip('/')}/reset-password?token={token}"
    subject, body_html, body_text = _email_body(user, link, lang)
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                f"{settings.NOTIFICATION_SERVICE_URL}/internal/send-email",
                headers=_notify_headers(),
                json={
                    "to": user.email,
                    "subject": subject,
                    "html": body_html,
                    "text": body_text,
                },
            )
        if resp.status_code != 200:
            logger.warning("password reset: email not sent (%s)", resp.status_code)
    except Exception:
        logger.exception("password reset: worker.notify unreachable")


async def consume_token(token: str) -> UUID | None:
    """The user of a valid reset token, which is used up; None if invalid/expired."""
    r = aioredis.from_url(settings.REDIS_URL)
    try:
        user_id = await r.getdel(_token_key(token))
        if user_id is None:
            return None
        user_id = user_id.decode() if isinstance(user_id, bytes) else user_id
        await r.delete(f"pwreset:user:{user_id}")
        return UUID(user_id)
    finally:
        await r.aclose()


async def set_new_password(db: AsyncSession, user: User, password: str) -> None:
    """Set the password and sign out every existing session of the account."""
    user.password_hash = get_password_hash(password)
    user.password_changed_at = datetime.now(UTC)
    await db.commit()
    # a lockout from earlier wrong passwords no longer applies
    try:
        r = aioredis.from_url(settings.REDIS_URL)
        await r.delete(f"login:failed:{user.email}")
        await r.aclose()
    except Exception:
        pass
