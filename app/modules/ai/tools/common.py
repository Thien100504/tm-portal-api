"""
Helpers shared by the tools: results ("OK:" / "FAILED: <reason>" plus a toast
marker), argument parsing, and member / sprint / epic lookups.

Writes run in a SAVEPOINT (_write): a failed tool undoes only its own changes.
db.rollback() expired every loaded object, the user included, and the next tool
call then failed with MissingGreenlet, shown as "connection error".
"""

import json
import uuid
from contextlib import asynccontextmanager
from datetime import date

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.project import ProjectMember
from app.models.user import User
from app.modules.sprints.manager import sprint_manager

from .schema import REASONS


def _invalid_reason(exc: Exception) -> str:
    """What was wrong with the model's arguments, for the model to fix them.

    Built from the field names and pydantic's error types, never from the
    exception's text: that is shown to the user through the reply, and an
    exception message can carry internals (CodeQL py/stack-trace-exposure).
    """
    errors = getattr(exc, "errors", None)
    if not callable(errors):
        return "a value has the wrong format"
    parts = []
    for err in errors()[:3]:
        field = ".".join(str(p) for p in err.get("loc", ()) if isinstance(p, str))
        kind = str(err.get("type", "invalid")).replace("_", " ")
        parts.append(f"{field}: {kind}" if field else kind)
    return "; ".join(parts) or "invalid input"


def _toast(kind: str, key: str, **params) -> str:
    """Toast marker that the chat UI shows in the user's language (key = i18n key)."""
    payload = json.dumps({"key": key, "params": params}, ensure_ascii=False)
    return f"[toast:{kind}]{payload}[/toast]"


def _ok(message: str, toast: str | None = None) -> str:
    return f"{toast}\nOK: {message}" if toast else f"OK: {message}"


def _failed(
    reason: str, reason_key: str = "chatbot.reason.unexpected", toast: bool = True
) -> str:
    text = (
        f"FAILED: {reason}. Nothing was changed. Tell the user it was not done and why."
    )
    if not toast:
        return text
    marker = _toast("error", "chatbot.toast.action_failed", reason_key=reason_key)
    return f"{marker}\n{text}"


def _refused(exc: HTTPException) -> str:
    detail = str(exc.detail)
    return _failed(
        REASONS.get(detail, f"the app refused it ({detail})"), reason_key=detail
    )


@asynccontextmanager
async def _write(db: AsyncSession):
    """One tool's changes in a SAVEPOINT, committed at the end. A failure undoes
    only them and keeps every loaded object (user, project...) usable."""
    async with db.begin_nested():
        yield
    await db.commit()


def _uuid(value) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _date(value) -> date | None:
    return date.fromisoformat(str(value)[:10]) if value else None


# ── helpers used by several tools ─────────────────────────────────────────────


async def _members(db: AsyncSession, project_id: uuid.UUID) -> list[User]:
    rows = await db.execute(
        select(User)
        .join(ProjectMember, ProjectMember.user_id == User.id)
        .where(
            ProjectMember.project_id == project_id, ProjectMember.is_deleted.is_(False)
        )
        .order_by(User.full_name)
    )
    return list(rows.scalars().all())


async def _resolve_assignee(
    db: AsyncSession, project_id: uuid.UUID, wanted: str, me: User
) -> tuple[uuid.UUID | None, str | None]:
    """'me', 'none', or a member's email / name -> (user id, error)."""
    wanted = wanted.strip()
    if wanted.lower() in (
        "me",
        "tôi",
        "toi",
        "mình",
        "minh",
    ):  # vi-ok: Vietnamese user phrases
        return me.id, None
    if wanted.lower() in ("none", "nobody", "unassigned"):
        return None, None
    members = await _members(db, project_id)
    low = wanted.lower()
    exact = [
        m
        for m in members
        if low in ((m.email or "").lower(), (m.full_name or "").lower())
    ]
    partial = [m for m in members if low in (m.full_name or "").lower()]
    found = exact or partial
    if len(found) == 1:
        return found[0].id, None
    if not found:
        return None, f"no project member matches '{wanted}' (call list_members)"
    return None, f"'{wanted}' matches several members; ask the user which one"


SPRINT_CLEAR = ("backlog", "none", "no sprint", "null", "")
SPRINT_CURRENT = (
    "current",
    "active",
    "this sprint",
    "hiện tại",
    "đang chạy",
)  # vi-ok: Vietnamese user phrases


async def _resolve_sprint(
    db: AsyncSession, project_id: uuid.UUID, wanted
) -> tuple[uuid.UUID | None, str | None, str | None]:
    """A sprint argument -> (sprint id, its name, error). 'backlog' gives (None, None, None).
    Only a planned or active sprint can receive tasks."""
    text = str(wanted or "").strip()
    low = text.lower()
    if low in SPRINT_CLEAR:
        return None, None, None
    sprints = await sprint_manager.get_sprints_by_project(db, project_id)
    if low in SPRINT_CURRENT:
        found = [s for s in sprints if s.status == "active"]
        if not found:
            return None, None, "no sprint is active in this project (call list_sprints)"
    else:
        as_id = _uuid(text)
        found = [s for s in sprints if s.id == as_id] if as_id else []
        found = found or [s for s in sprints if s.name.lower() == low]
        found = found or [s for s in sprints if low in s.name.lower()]
        if not found:
            return None, None, f"no sprint matches '{text}' (call list_sprints)"
        if len(found) > 1:
            return (
                None,
                None,
                f"'{text}' matches several sprints; ask the user which one",
            )
    sprint = found[0]
    if sprint.status == "completed":
        return (
            None,
            None,
            f"sprint '{sprint.name}' is completed; tasks can go only to a planned or active sprint",
        )
    return sprint.id, sprint.name, None


def _deadline_arg(value, tz: str | None):
    """deadline argument -> (deadline, clear, error).

    A date (YYYY-MM-DD) is the end of that day in the user's time zone, like the
    task form; 'none' clears the deadline.
    """
    from app.modules.ai.user_time import deadline_from_day

    text = str(value or "").strip()
    if text.lower() in ("none", "null", ""):
        return None, True, None
    try:
        day = date.fromisoformat(text[:10])
    except ValueError:
        return None, False, "deadline must be a date like 2026-12-10, or 'none'"
    return deadline_from_day(day, tz), False, None


def _epic_arg(value) -> tuple[uuid.UUID | None, bool]:
    """epic_id argument -> (id, clear)."""
    if value is None:
        return None, False
    if str(value).strip().lower() in ("none", "null", ""):
        return None, True
    return _uuid(value), False
