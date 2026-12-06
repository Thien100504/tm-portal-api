"""Connect a project (or a member's topic) to a Telegram chat.

Telegram only tells a bot a chat's id through updates (getUpdates), and the
bot token stays on the server, so users cannot look the id up themselves.
Instead the app hands out a one-time link code; the user sends
"/link@<bot> CODE" in the group (or in their topic), and the API reads the
bot's updates to find the chat that sent it. Matching on a code the caller
holds means nobody can list or claim a group they are not in.

With the bot's default privacy mode a group only delivers commands addressed
to the bot, which is exactly what this needs.
"""

import json
import logging
import re
import secrets
import uuid
from dataclasses import dataclass
from typing import Any

import httpx

from app.config import get_settings
from app.core.redis import redis_client

logger = logging.getLogger(__name__)

LINK_TTL = 600  # seconds a link code stays valid
_BOT_TTL = 3600
_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O or 1/I/L to mistype
CODE_LEN = 8
CODE_RE = re.compile(rf"[{_ALPHABET}]{{{CODE_LEN}}}")
_COMMAND = re.compile(
    rf"^/link(?:@(\w+))?\s+([{_ALPHABET}]{{{CODE_LEN}}})\s*$", re.IGNORECASE
)

_KEY_BOT = "tg:bot"
_KEY_OFFSET = "tg:offset"
_KEY_LOCK = "tg:poll:lock"


def _key(code: str) -> str:
    return f"tg:link:{code}"


def _result_key(code: str) -> str:
    return f"tg:link:{code}:result"


class TelegramError(Exception):
    """A problem talking to Telegram; .code is the i18n key sent to the UI."""

    def __init__(self, code: str, status: int = 503):
        super().__init__(code)
        self.code = code
        self.status = status


@dataclass
class Link:
    code: str
    kind: str  # "group" or "topic"
    user_id: str
    project_id: str | None


def _token() -> str:
    return get_settings().TELEGRAM_BOT_TOKEN.strip()


async def _call(method: str, **params: Any) -> Any:
    """One Bot API call. Errors never carry the URL: it holds the token."""
    token = _token()
    if not token:
        raise TelegramError("telegram.not_configured")
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                f"https://api.telegram.org/bot{token}/{method}", json=params
            )
    except httpx.HTTPError:
        logger.warning("Telegram %s: request failed", method)
        raise TelegramError("telegram.unreachable", 502) from None
    if resp.status_code in (401, 404):
        raise TelegramError("telegram.bad_token")
    if resp.status_code == 409:
        # getUpdates is refused while the bot has a webhook
        raise TelegramError("telegram.webhook_set")
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if not body.get("ok"):
        logger.warning("Telegram %s: HTTP %s", method, resp.status_code)
        raise TelegramError("telegram.unreachable", 502)
    return body.get("result")


async def bot_username() -> str | None:
    """The bot's @username (None when no token is set)."""
    if not _token():
        return None
    r = redis_client(decode=True)
    cached = await r.get(_KEY_BOT)
    if cached:
        return cached
    me = await _call("getMe")
    name = (me or {}).get("username")
    if name:
        await r.set(_KEY_BOT, name, ex=_BOT_TTL)
    return name


async def create_link(
    kind: str, user_id: uuid.UUID, project_id: uuid.UUID | None
) -> Link:
    username = await bot_username()
    if not username:
        raise TelegramError("telegram.not_configured")
    code = "".join(secrets.choice(_ALPHABET) for _ in range(CODE_LEN))
    link = Link(code, kind, str(user_id), str(project_id) if project_id else None)
    await redis_client(decode=True).set(
        _key(code),
        json.dumps(
            {"kind": kind, "user_id": link.user_id, "project_id": link.project_id}
        ),
        ex=LINK_TTL,
    )
    return link


async def get_link(code: str, user_id: uuid.UUID) -> Link | None:
    """The caller's own unexpired link, else None."""
    if not CODE_RE.fullmatch(code):
        return None
    raw = await redis_client(decode=True).get(_key(code))
    if not raw:
        return None
    data = json.loads(raw)
    if data.get("user_id") != str(user_id):
        return None
    return Link(code, data["kind"], data["user_id"], data.get("project_id"))


async def link_result(link: Link) -> dict | None:
    """The chat that sent the link's command, once it has arrived."""
    r = redis_client(decode=True)
    raw = await r.get(_result_key(link.code))
    if raw is None:
        await poll_updates()
        raw = await r.get(_result_key(link.code))
    return json.loads(raw) if raw else None


def _chat_from(msg: dict) -> dict:
    chat = msg.get("chat") or {}
    topic = None
    if msg.get("is_topic_message"):
        created = (msg.get("reply_to_message") or {}).get("forum_topic_created") or {}
        topic = {"id": str(msg.get("message_thread_id")), "name": created.get("name")}
    return {
        "chat_id": str(chat.get("id")),
        "chat_title": chat.get("title") or chat.get("first_name") or "",
        "chat_type": chat.get("type"),
        "is_forum": bool(chat.get("is_forum")),
        "topic": topic,
    }


def _wrong_place(kind: str, found: dict) -> str | None:
    """Why the command cannot link from where it was sent, else None."""
    if found["chat_type"] == "private":
        return "⚠️ TaskFlow: hãy gửi lệnh này trong nhóm, không phải chat riêng với bot. / Send this in the group, not in a private chat."
    if kind == "topic" and not found["topic"]:
        return "⚠️ TaskFlow: hãy gửi lệnh này bên trong topic của bạn. / Send this inside your topic."
    return None


async def poll_updates() -> None:
    """Read the bot's pending updates and record every link command in them.

    One poll at a time (Redis lock); the offset is moved past what was read,
    so Telegram drops those updates and later polls stay small."""
    r = redis_client(decode=True)
    if not await r.set(_KEY_LOCK, "1", nx=True, ex=20):
        return
    try:
        username = (await bot_username() or "").lower()
        offset = await r.get(_KEY_OFFSET)
        params: dict[str, Any] = {"timeout": 0, "limit": 100}
        if offset:
            params["offset"] = int(offset)
        updates = await _call("getUpdates", **params) or []
        last = None
        for update in updates:
            last = update.get("update_id", last)
            msg = update.get("message")
            if not msg or not isinstance(msg.get("text"), str):
                continue
            m = _COMMAND.match(msg["text"].strip())
            if not m or (m.group(1) and m.group(1).lower() != username):
                continue
            code = m.group(2).upper()
            raw = await r.get(_key(code))
            if not raw:
                continue
            kind = json.loads(raw).get("kind")
            found = _chat_from(msg)
            problem = _wrong_place(kind, found)
            # one use: the first chat to send the code wins; a later /link with
            # the same code (someone else who saw it) changes nothing
            if not problem and not await r.set(
                _result_key(code), json.dumps(found), ex=LINK_TTL, nx=True
            ):
                problem = (
                    "⚠️ TaskFlow: mã này đã được dùng. / This code was already used."
                )
            # sent from the wrong place, the code stays unused: send it again
            try:
                reply: dict[str, Any] = {
                    "chat_id": msg["chat"]["id"],
                    "text": problem or "✅ TaskFlow: đã kết nối. / Connected.",
                }
                if found["topic"]:
                    reply["message_thread_id"] = msg.get("message_thread_id")
                await _call("sendMessage", **reply)
            except TelegramError:
                pass  # the link still worked; the confirmation is a courtesy
        if last is not None:
            await r.set(_KEY_OFFSET, str(int(last) + 1))
    finally:
        await r.delete(_KEY_LOCK)
