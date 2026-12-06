"""A workspace's life: archive / restore, hand it to another member, leave it.

Shared by the owner's endpoints and the system admin's. Callers check who may
do it; these functions check the workspace's own rules and commit.

Archiving a workspace archives its live projects too (marked
archived_with_workspace), so the existing read-only rules of archived projects
apply everywhere (API, tasks, comments, the AI assistant). Restoring brings back
only those; a project archived on its own stays archived.
"""

from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.project import Project, ProjectMember
from app.models.rbac import Role
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember

WORKSPACE_ADMIN_ROLE = "Workspace Admin"


def ensure_workspace_active(ws: Workspace) -> None:
    """An archived workspace can only be viewed: every change is refused."""
    if ws.archived_at is not None:
        raise HTTPException(status_code=409, detail="workspace.archived")


async def ensure_workspace_id_active(
    db: AsyncSession, workspace_id: UUID | None
) -> None:
    """ensure_workspace_active by id (nothing to check without one)."""
    ws = await db.get(Workspace, workspace_id) if workspace_id else None
    if ws is not None:
        ensure_workspace_active(ws)


async def _personal_count(db: AsyncSession, owner_id: UUID) -> int:
    """Live (not archived) personal workspaces of a user."""
    return (
        await db.scalar(
            select(func.count(Workspace.id)).where(
                Workspace.owner_id == owner_id,
                Workspace.type == "personal",
                Workspace.archived_at.is_(None),
            )
        )
        or 0
    )


async def archive_workspace(db: AsyncSession, ws: Workspace) -> Workspace:
    if ws.archived_at is not None:
        raise HTTPException(status_code=409, detail="workspace.already_archived")
    # everyone keeps one personal workspace to work in
    if ws.type == "personal" and await _personal_count(db, ws.owner_id) <= 1:
        raise HTTPException(status_code=400, detail="workspace.last_personal")
    ws.archived_at = datetime.now(UTC)
    await db.execute(
        update(Project)
        .where(
            Project.workspace_id == ws.id,
            Project.is_deleted.is_(False),
            Project.status != "archived",
        )
        .values(status="archived", archived_with_workspace=True)
    )
    await db.commit()
    await db.refresh(ws)
    return ws


async def unarchive_workspace(db: AsyncSession, ws: Workspace) -> Workspace:
    if ws.archived_at is None:
        raise HTTPException(status_code=409, detail="workspace.not_archived")
    ws.archived_at = None
    await db.execute(
        update(Project)
        .where(
            Project.workspace_id == ws.id,
            Project.archived_with_workspace.is_(True),
        )
        .values(status="active", archived_with_workspace=False)
    )
    await db.commit()
    await db.refresh(ws)
    return ws


async def _live_member(
    db: AsyncSession, workspace_id: UUID, user_id: UUID
) -> WorkspaceMember | None:
    return await db.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user_id,
            WorkspaceMember.is_deleted.is_(False),
        )
    )


async def transfer_ownership(
    db: AsyncSession, ws: Workspace, new_owner_id: UUID
) -> Workspace:
    """The new owner must be a member of this team workspace. The old owner
    stays, as a Workspace Admin."""
    ensure_workspace_active(ws)
    if ws.type == "personal":
        raise HTTPException(
            status_code=400, detail="workspace.personal_not_transferable"
        )
    if new_owner_id == ws.owner_id:
        raise HTTPException(status_code=400, detail="workspace.already_owner")
    new_owner = await db.get(User, new_owner_id)
    member = await _live_member(db, ws.id, new_owner_id)
    if not new_owner or not new_owner.is_active or not member:
        raise HTTPException(status_code=400, detail="workspace.new_owner_not_member")

    admin_role_id = await db.scalar(
        select(Role.id).where(
            Role.name == WORKSPACE_ADMIN_ROLE,
            Role.scope == "workspace",
            Role.is_system_default.is_(True),
            Role.is_deleted.is_(False),
        )
    )
    old_owner_id = ws.owner_id
    # the owner has no member row of their own: give the old owner one
    old = await db.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == ws.id,
            WorkspaceMember.user_id == old_owner_id,
        )
    )
    if old is None:
        db.add(
            WorkspaceMember(
                workspace_id=ws.id, user_id=old_owner_id, role_id=admin_role_id
            )
        )
    else:
        old.is_deleted = False
        old.deleted_at = None
        old.role_id = admin_role_id
    # ...and the new owner's goes: an owner is never listed as a member
    member.is_deleted = True
    member.deleted_at = datetime.now(UTC)
    ws.owner_id = new_owner_id
    await db.commit()
    await db.refresh(ws)
    return ws


async def leave_workspace(db: AsyncSession, ws: Workspace, user: User) -> None:
    """A member leaves: their workspace membership and their places in its
    projects go. The owner hands the workspace over first."""
    if ws.owner_id == user.id:
        raise HTTPException(status_code=400, detail="workspace.owner_cannot_leave")
    owns = await db.scalar(
        select(func.count(Project.id)).where(
            Project.workspace_id == ws.id,
            Project.owner_id == user.id,
            Project.is_deleted.is_(False),
        )
    )
    if owns:
        raise HTTPException(status_code=409, detail="workspace.leave_owns_projects")
    member = await _live_member(db, ws.id, user.id)
    project_ids = select(Project.id).where(Project.workspace_id == ws.id)
    in_projects = await db.scalar(
        select(func.count()).where(
            ProjectMember.user_id == user.id,
            ProjectMember.project_id.in_(project_ids),
            ProjectMember.is_deleted.is_(False),
        )
    )
    if member is None and not in_projects:
        raise HTTPException(status_code=404, detail="workspace.not_member")

    now = datetime.now(UTC)
    if member is not None:
        member.is_deleted = True
        member.deleted_at = now
    await db.execute(
        update(ProjectMember)
        .where(
            ProjectMember.user_id == user.id,
            ProjectMember.project_id.in_(project_ids),
            ProjectMember.is_deleted.is_(False),
        )
        .values(is_deleted=True, deleted_at=now)
    )
    from app.modules.projects.membership import unassign_open_tasks

    await unassign_open_tasks(db, user.id, project_ids)
    await db.commit()
