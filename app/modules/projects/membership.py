"""Who can still see a project.

Notifications about a project's tasks (events, deadline reminders, automation
messages) go only to people who can still open the project, and someone who
leaves or is removed is taken off its open tasks: otherwise they kept getting
email and Telegram messages with task names and deadlines after leaving.

"Can open" is the rule of project_manager.get_project_for_user: the project
owner, a live project member, the workspace owner or a live workspace member
(a workspace owner or Workspace Admin who created a task in someone else's
project still hears about it)."""

import uuid
from collections.abc import Iterable

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.project import Project, ProjectMember
from app.models.task import Task
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember


async def active_member_ids(
    db: AsyncSession, project_id: uuid.UUID, user_ids: Iterable[uuid.UUID | None]
) -> set[uuid.UUID]:
    """Those of user_ids who can still open the project (same rule as
    get_project_for_user) and whose account is active."""
    ids = {uid for uid in user_ids if uid}
    if not ids:
        return set()
    row = (
        await db.execute(
            select(Project.owner_id, Project.workspace_id, Workspace.owner_id)
            .outerjoin(Workspace, Workspace.id == Project.workspace_id)
            .where(Project.id == project_id)
        )
    ).first()
    if row is None:
        return set()
    project_owner, workspace_id, workspace_owner = row
    allowed = {uid for uid in (project_owner, workspace_owner) if uid in ids}
    allowed |= set(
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
    if workspace_id is not None:
        allowed |= set(
            (
                await db.scalars(
                    select(WorkspaceMember.user_id).where(
                        WorkspaceMember.workspace_id == workspace_id,
                        WorkspaceMember.user_id.in_(ids),
                        WorkspaceMember.is_deleted.is_(False),
                    )
                )
            ).all()
        )
    if not allowed:
        return set()
    return set(
        (
            await db.scalars(
                select(User.id).where(User.id.in_(allowed), User.is_active.is_(True))
            )
        ).all()
    )


async def unassign_open_tasks(db: AsyncSession, user_id: uuid.UUID, project_ids) -> int:
    """Take user_id off the open tasks of these projects (a list or a subquery).
    Done tasks keep their assignee, for the on-time report. Boards open on
    those projects refetch their tasks once the change is committed."""
    from app.events import outbox
    from app.modules.websocket.manager import manager

    changed = (
        await db.execute(
            update(Task)
            .where(
                Task.assignee_id == user_id,
                Task.project_id.in_(project_ids),
                Task.status != "done",
                Task.is_deleted.is_(False),
            )
            .values(assignee_id=None)
            .returning(Task.project_id)
            .execution_options(synchronize_session=False)
        )
    ).all()
    for project_id in {row[0] for row in changed}:

        async def push(project_id=project_id) -> None:
            await manager.broadcast_to_project(
                project_id, {"action": "invalidate", "entity": "tasks"}
            )

        await outbox.after_commit(db, push)
    return len(changed)
