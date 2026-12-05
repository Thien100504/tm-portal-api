from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import User
from app.models.project import Project
from app.models.workspace import Workspace
from app.modules.admin import audit, system
from app.modules.admin.manager import admin_manager
from app.modules.admin.schemas import (
    AdminAuditLogPage,
    AdminProjectPage,
    AdminProjectResponse,
    AdminUserPage,
    AdminUserResponse,
    AdminUserUpdate,
    AdminWorkspaceDetail,
    AdminWorkspacePage,
    AdminWorkspaceTransfer,
    WorkspaceAdminResponse,
)
from app.modules.workspaces import lifecycle
from app.modules.workspaces.manager import workspace_manager
from app.modules.auth.dependencies import require_admin

router = APIRouter(
    prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)]
)


PAGE_SIZE = Query(20, ge=1, le=100)
OFFSET = Query(0, ge=0)


@router.get("/users", response_model=AdminUserPage)
async def list_users(
    q: str | None = Query(None, max_length=100),
    status_filter: Literal["all", "active", "blocked"] = Query("all", alias="status"),
    limit: int = PAGE_SIZE,
    offset: int = OFFSET,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """A page of users; q matches name or email (admin only)."""
    items, total = await admin_manager.list_users(db, q, status_filter, limit, offset)
    return {"items": items, "total": total}


@router.put("/users/{user_id}/role", response_model=AdminUserResponse)
async def update_user_role(
    user_id: UUID,
    role: str = Body(..., embed=True),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(require_admin),
):
    """Change a user's system role (admin only)."""
    if role not in ["admin", "user"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="admin.invalid_role"
        )
    return await admin_manager.update_user_role(
        db, user_id, role, actor_id=current_user.id, actor=current_user
    )


@router.put("/users/{user_id}/status", response_model=AdminUserResponse)
async def update_user_status(
    user_id: UUID,
    is_active: bool = Body(..., embed=True),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(require_admin),
):
    """Activate/deactivate a user (admin only)."""
    return await admin_manager.update_user_status(
        db, user_id, is_active, actor_id=current_user.id, actor=current_user
    )


@router.get("/workspaces", response_model=AdminWorkspacePage)
async def list_workspaces(
    q: str | None = Query(None, max_length=100),
    status_filter: Literal["all", "active", "archived"] = Query("all", alias="status"),
    limit: int = PAGE_SIZE,
    offset: int = OFFSET,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """A page of workspaces; q matches its name or the owner (admin only)."""
    items, total = await admin_manager.list_workspaces(
        db, q, status_filter, limit, offset
    )
    return {"items": items, "total": total}


@router.put("/users/{user_id}/profile", response_model=AdminUserResponse)
async def update_user_profile(
    user_id: UUID,
    profile_in: AdminUserUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(require_admin),
):
    """Update a user's name and email (admin only)."""
    return await admin_manager.update_user_profile(
        db,
        user_id,
        full_name=profile_in.full_name,
        email=profile_in.email,
        actor=current_user,
    )


@router.put("/users/{user_id}/reset-password", response_model=AdminUserResponse)
async def reset_user_password(
    user_id: UUID,
    new_password: str = Body(..., embed=True),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(require_admin),
):
    """Reset a user's password (admin only)."""
    if len(new_password) < 6:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="admin.password_too_short"
        )
    return await admin_manager.reset_user_password(
        db, user_id, new_password, actor=current_user
    )


@router.get("/overview")
async def overview(db: AsyncSession = Depends(get_db, scope="function")):
    """System figures: users, workspaces, projects, tasks (admin only)."""
    return await system.overview(db)


async def _workspace(db: AsyncSession, workspace_id: UUID) -> Workspace:
    ws = await db.get(Workspace, workspace_id)
    if not ws:
        raise HTTPException(status_code=404, detail="workspace.not_found")
    return ws


@router.get("/workspaces/{workspace_id}", response_model=AdminWorkspaceDetail)
async def workspace_detail(
    workspace_id: UUID, db: AsyncSession = Depends(get_db, scope="function")
):
    """A workspace's owner, members and projects (admin only)."""
    return await system.workspace_detail(db, workspace_id)


@router.post(
    "/workspaces/{workspace_id}/archive", response_model=WorkspaceAdminResponse
)
async def archive_workspace(
    workspace_id: UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(require_admin),
):
    """Archive a workspace and its projects (admin only)."""
    ws = await _workspace(db, workspace_id)
    audit.record(db, current_user, "workspace.archive", "workspace", ws.id, ws.name)
    await lifecycle.archive_workspace(db, ws)
    await workspace_manager._broadcast_workspace_update(db, workspace_id)
    return await _workspace_row(db, workspace_id)


@router.post(
    "/workspaces/{workspace_id}/unarchive", response_model=WorkspaceAdminResponse
)
async def unarchive_workspace(
    workspace_id: UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(require_admin),
):
    """Restore an archived workspace (admin only)."""
    ws = await _workspace(db, workspace_id)
    audit.record(db, current_user, "workspace.unarchive", "workspace", ws.id, ws.name)
    await lifecycle.unarchive_workspace(db, ws)
    await workspace_manager._broadcast_workspace_update(db, workspace_id)
    return await _workspace_row(db, workspace_id)


@router.post(
    "/workspaces/{workspace_id}/transfer", response_model=WorkspaceAdminResponse
)
async def transfer_workspace(
    workspace_id: UUID,
    body: AdminWorkspaceTransfer,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(require_admin),
):
    """Hand a team workspace to one of its members (admin only)."""
    ws = await _workspace(db, workspace_id)
    old_owner = await db.get(User, ws.owner_id)
    new_owner = await db.get(User, body.user_id)
    audit.record(
        db,
        current_user,
        "workspace.transfer",
        "workspace",
        ws.id,
        ws.name,
        before=old_owner.email if old_owner else None,
        after=new_owner.email if new_owner else None,
    )
    await lifecycle.transfer_ownership(db, ws, body.user_id)
    await workspace_manager._broadcast_workspace_update(db, workspace_id)
    return await _workspace_row(db, workspace_id)


@router.delete("/workspaces/{workspace_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_workspace(
    workspace_id: UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(require_admin),
):
    """Delete a workspace with no projects left (admin only)."""
    ws = await _workspace(db, workspace_id)
    await workspace_manager.ensure_deletable(db, ws)
    audit.record(db, current_user, "workspace.delete", "workspace", ws.id, ws.name)
    await db.delete(ws)
    await db.commit()


async def _workspace_row(db: AsyncSession, workspace_id: UUID) -> dict:
    rows, _ = await admin_manager.list_workspaces(db, ids=[workspace_id], limit=None)
    return rows[0]


@router.get("/projects", response_model=AdminProjectPage)
async def list_projects(
    q: str | None = Query(None, max_length=100),
    status_filter: Literal["all", "active", "archived"] = Query("all", alias="status"),
    limit: int = PAGE_SIZE,
    offset: int = OFFSET,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """A page of projects; q matches the project, workspace or owner (admin only)."""
    items, total = await system.list_projects(db, q, status_filter, limit, offset)
    return {"items": items, "total": total}


async def _set_project_archived(
    db: AsyncSession, project_id: UUID, actor: User, archived: bool
) -> dict:
    project = await db.get(Project, project_id)
    if not project or project.is_deleted:
        raise HTTPException(status_code=404, detail="project.not_found")
    if not archived and project.workspace_id:
        ws = await db.get(Workspace, project.workspace_id)
        if ws is not None:
            lifecycle.ensure_workspace_active(ws)
    if (project.status == "archived") != archived:
        audit.record(
            db,
            actor,
            "project.archive" if archived else "project.unarchive",
            "project",
            project.id,
            project.name,
        )
        project.status = "archived" if archived else "active"
        project.archived_with_workspace = False
        await db.commit()
    items, _ = await system.list_projects(db, ids=[project_id], limit=None)
    return items[0]


@router.post("/projects/{project_id}/archive", response_model=AdminProjectResponse)
async def archive_project(
    project_id: UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(require_admin),
):
    """Archive a project (admin only)."""
    return await _set_project_archived(db, project_id, current_user, True)


@router.post("/projects/{project_id}/unarchive", response_model=AdminProjectResponse)
async def unarchive_project(
    project_id: UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(require_admin),
):
    """Restore an archived project (admin only)."""
    return await _set_project_archived(db, project_id, current_user, False)


@router.get("/audit-logs", response_model=AdminAuditLogPage)
async def audit_logs(
    action: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """What admins did, newest first (admin only)."""
    items, total = await audit.list_entries(db, action, limit, offset)
    return {"items": items, "total": total}
