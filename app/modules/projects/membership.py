"""Who still belongs to a project.

Notifications about a project's tasks (events, deadline reminders, automation
messages) go only to people still in it, and someone who leaves or is removed
is taken off its open tasks: otherwise they kept getting email and Telegram
messages with task names and deadlines after leaving."""

import uuid
from collections.abc import Iterable

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.project import Project, ProjectMember
from app.models.task import Task
from app.models.user import User


async def active_member_ids(
    db: AsyncSession, project_id: uuid.UUID, user_ids: Iterable[uuid.UUID | None]
) -> set[uuid.UUID]:
    """Those of user_ids who are still in the project (its owner or a live
    member) and whose account is active."""
    ids = {uid for uid in user_ids if uid}
    if not ids:
        return set()
    owner_id = await db.scalar(select(Project.owner_id).where(Project.id == project_id))
    members = set(
        (
            await db.scalars(
                select(ProjectMember.user_id).where(
                    ProjectMember.project_id == project_id,
                    ProjectMember.user_id.in_(ids),
                    ProjectMember.is_deleted.is_(False),
                )
            )
        ).all()
    )
    if owner_id in ids:
        members.add(owner_id)
    if not members:
        return set()
    return set(
        (
            await db.scalars(
                select(User.id).where(User.id.in_(members), User.is_active.is_(True))
            )
        ).all()
    )


async def unassign_open_tasks(db: AsyncSession, user_id: uuid.UUID, project_ids) -> int:
    """Take user_id off the open tasks of these projects (a list or a subquery).
    Done tasks keep their assignee, for the on-time report."""
    result = await db.execute(
        update(Task)
        .where(
            Task.assignee_id == user_id,
            Task.project_id.in_(project_ids),
            Task.status != "done",
            Task.is_deleted.is_(False),
        )
        .values(assignee_id=None)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount or 0
