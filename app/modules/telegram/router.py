"""Telegram connection: the bot's name and one-time link codes."""

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import User
from app.modules.auth.dependencies import get_current_active_user
from app.modules.projects.dependencies import get_project_access, get_project_pm_access
from app.modules.telegram import service

router = APIRouter(prefix="/telegram", tags=["telegram"])


class BotInfo(BaseModel):
    configured: bool
    username: str | None = None


class LinkCreate(BaseModel):
    # group: the project's group chat (project_id is None while creating one);
    # topic: the caller's own topic in the project's group
    kind: Literal["group", "topic"]
    project_id: uuid.UUID | None = None


class LinkOut(BaseModel):
    code: str
    command: str
    bot_username: str
    expires_in: int


class LinkTopic(BaseModel):
    id: str
    name: str | None = None


class LinkStatus(BaseModel):
    status: Literal["pending", "linked"]
    chat_id: str | None = None
    chat_title: str | None = None
    chat_type: str | None = None
    is_forum: bool = False
    topic: LinkTopic | None = None


def _raise(exc: service.TelegramError):
    raise HTTPException(status_code=exc.status, detail=exc.code) from None


@router.get("/bot", response_model=BotInfo)
async def get_bot():
    """Whether the server has a bot, and its @username. Public: the user guide
    (/docs, no sign-in) names the bot to add; the name is public anyway."""
    try:
        name = await service.bot_username()
    except service.TelegramError:
        name = None
    return BotInfo(configured=bool(name), username=name)


@router.post("/links", response_model=LinkOut, status_code=201)
async def create_link(
    body: LinkCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """A code to send in the group: only the PM may connect a project's group,
    and any member may connect their own topic."""
    if body.kind == "topic":
        if not body.project_id:
            raise HTTPException(status_code=422, detail="telegram.project_required")
        await get_project_access(body.project_id, db, current_user)
    elif body.project_id:
        await get_project_pm_access(body.project_id, db, current_user)
    try:
        link = await service.create_link(body.kind, current_user.id, body.project_id)
        username = await service.bot_username()
    except service.TelegramError as exc:
        _raise(exc)
    return LinkOut(
        code=link.code,
        command=f"/link@{username} {link.code}",
        bot_username=username,
        expires_in=service.LINK_TTL,
    )


@router.get("/links/{code}", response_model=LinkStatus)
async def get_link_status(
    code: str,
    current_user: User = Depends(get_current_active_user),
):
    """Whether the code has been sent yet, and from which chat."""
    link = await service.get_link(code.upper(), current_user.id)
    if not link:
        raise HTTPException(status_code=404, detail="telegram.link_expired")
    try:
        found = await service.link_result(link)
    except service.TelegramError as exc:
        _raise(exc)
    if not found:
        return LinkStatus(status="pending")
    return LinkStatus(status="linked", **found)
