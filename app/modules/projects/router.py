import uuid

from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pagination import Page, PageParams, page_params
from app.database import get_db
from app.events.project_events import project_events
from app.models.user import User
from app.models.workspace import Workspace
from app.modules.workspaces.features import feature_on
from app.modules.auth.dependencies import get_current_active_user
from app.modules.auth.manager import user_manager
from app.modules.projects.dependencies import get_project_access, get_project_pm_access
from app.models.project import Project
from app.modules.notifications import service as notification_service
from app.modules.workspaces.lifecycle import ensure_workspace_id_active
from app.modules.projects.manager import TRASH_DAYS, project_manager
from app.modules.projects.schemas import (
    ProjectPage,
    ProjectCreate,
    ProjectMemberCreate,
    ProjectMemberResponse,
    ProjectMemberUpdate,
    ProjectResponse,
    ProjectUpdate,
    TrashedProjectResponse,
)
from app.modules.rbac.manager import rbac_manager

router = APIRouter(prefix="/projects", tags=["projects"])


@router.get("", response_model=list[ProjectResponse])
async def get_projects(
    workspace_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """List the projects the user owns or is a member of."""
    return await project_manager.get_projects_for_user(
        db, current_user.id, workspace_id
    )


@router.get("/page", response_model=ProjectPage)
async def get_projects_page(
    workspace_id: uuid.UUID | None = None,
    status_filter: Literal["all", "active", "archived"] = Query("all", alias="status"),
    q: str | None = Query(None, max_length=100),
    page: PageParams = Depends(page_params),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """A page of the projects the user can see, newest first; q matches the
    name (accents optional). Also counts the active and archived ones."""
    return await project_manager.page_for_user(
        db, current_user.id, workspace_id, status_filter, q, page.limit, page.offset
    )


@router.get("/trash", response_model=list[TrashedProjectResponse])
async def get_trash(
    workspace_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """Deleted projects the user can restore or delete for good (their own, or
    in a workspace they administer). Each is deleted for good TRASH_DAYS days
    after it was deleted."""
    from datetime import timedelta

    from app.models.user import User as UserModel

    projects = await project_manager.trashed_for_user(db, current_user.id, workspace_id)
    names: dict = {}
    out = []
    for p in projects:
        if p.deleted_by and p.deleted_by not in names:
            who = await db.get(UserModel, p.deleted_by)
            names[p.deleted_by] = who.full_name if who else None
        out.append(
            TrashedProjectResponse(
                id=p.id,
                name=p.name,
                description=p.description,
                workspace_id=p.workspace_id,
                methodology=p.methodology,
                deleted_at=p.deleted_at,
                purge_at=p.deleted_at + timedelta(days=TRASH_DAYS),
                deleted_by_name=names.get(p.deleted_by),
            )
        )
    return out


@router.post("", response_model=ProjectResponse, status_code=status.HTTP_201_CREATED)
async def create_project(
    project_in: ProjectCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """Create a project in a workspace the user belongs to."""
    if not project_in.workspace_id:
        raise HTTPException(status_code=422, detail="project.workspace_required")
    if not await project_manager.is_workspace_member(
        db, project_in.workspace_id, current_user.id
    ):
        raise HTTPException(status_code=403, detail="project.workspace_forbidden")
    await ensure_workspace_id_active(db, project_in.workspace_id)
    await _check_methodology(db, project_in.workspace_id, project_in.methodology)
    return await project_manager.create_project_with_owner(
        db, project_in, current_user.id
    )


@router.get("/{project_id}", response_model=ProjectResponse)
async def get_project(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """Get a project."""
    project = await get_project_access(project_id, db, current_user)
    return await project_manager.attach_member_count(db, project)


@router.put("/{project_id}", response_model=ProjectResponse)
async def update_project(
    project_id: uuid.UUID,
    project_in: ProjectUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """Update a project. Requires the owner or a Project Manager."""
    project = await get_project_pm_access(project_id, db, current_user)
    if project_in.methodology:
        await _check_methodology(db, project.workspace_id, project_in.methodology)
    return await project_manager.update(db, db_obj=project, obj_in=project_in)


async def _check_methodology(
    db: AsyncSession, workspace_id: uuid.UUID | None, methodology: str
) -> None:
    """Scrum runs on sprints: the workspace must use them (a personal one does not)."""
    if methodology != "scrum" or workspace_id is None:
        return
    from app.models.workspace import Workspace
    from app.modules.workspaces.features import feature_on

    workspace = await db.get(Workspace, workspace_id)
    if not feature_on(workspace, "enable_sprint"):
        raise HTTPException(status_code=400, detail="project.error_scrum_needs_sprints")


@router.delete("/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_project(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """Move a project to the trash (soft delete): restorable for TRASH_DAYS days,
    then deleted for good. The owner or a workspace admin only."""
    project = await get_project_access(project_id, db, current_user)

    if project.owner_id != current_user.id:
        is_admin = (
            project.workspace_id
            and await rbac_manager._check_workspace_admin_access(
                db, current_user.id, project.workspace_id
            )
        )
        if not is_admin:
            raise HTTPException(status_code=403, detail="project.owner_only")

    await project_manager.soft_delete(db, project, current_user.id)


async def _trashed_project(db: AsyncSession, project_id: uuid.UUID, user: User):
    """A project in the trash that this user may restore or delete for good."""
    project = await db.get(Project, project_id)
    if not project or not project.is_deleted:
        raise HTTPException(status_code=404, detail="project.not_in_trash")
    if project.owner_id != user.id and not (
        project.workspace_id
        and await rbac_manager._check_workspace_admin_access(
            db, user.id, project.workspace_id
        )
    ):
        raise HTTPException(status_code=403, detail="project.owner_only")
    return project


@router.post("/{project_id}/restore", status_code=status.HTTP_204_NO_CONTENT)
async def restore_project(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """Take a project out of the trash. The owner or a workspace admin only."""
    project = await _trashed_project(db, project_id, current_user)
    project.is_deleted = False
    project.deleted_at = None
    project.deleted_by = None
    await db.commit()


@router.delete("/{project_id}/permanent", status_code=status.HTTP_204_NO_CONTENT)
async def delete_project_forever(
    project_id: uuid.UUID,
    confirm: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """
    Delete a project in the trash for good, with its tasks, comments, sprints,
    phases, epics, automation rules and AI chats (the database cascades).
    `confirm` must be the project's name. Cannot be undone.
    """
    from sqlalchemy import delete

    project = await _trashed_project(db, project_id, current_user)
    if confirm.strip().casefold() != project.name.strip().casefold():
        raise HTTPException(status_code=400, detail="project.confirm_name_mismatch")
    await db.execute(delete(Project).where(Project.id == project.id))
    await db.commit()
    # its notifications live in worker.notify's own database
    await notification_service.delete_for_project(project.id)


@router.post("/{project_id}/archive", response_model=ProjectResponse)
async def archive_project(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """Archive a project: it can only be viewed until it is restored, and is left
    out of the dashboard, reminders and the workspace assistant. Owner or PM."""
    project = await get_project_pm_access(
        project_id, db, current_user, allow_archived=True
    )
    return await project_manager.update(
        db, db_obj=project, obj_in={"status": "archived"}
    )


@router.post("/{project_id}/unarchive", response_model=ProjectResponse)
async def unarchive_project(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """Bring an archived project back to active. Owner or PM."""
    project = await get_project_pm_access(
        project_id, db, current_user, allow_archived=True
    )
    # its workspace is archived: restore the workspace instead
    await ensure_workspace_id_active(db, project.workspace_id)
    return await project_manager.update(
        db,
        db_obj=project,
        obj_in={"status": "active", "archived_with_workspace": False},
    )


@router.get("/{project_id}/members", response_model=list[ProjectMemberResponse])
async def get_members(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """List the project members."""
    await get_project_access(project_id, db, current_user)
    return await project_manager.get_all_members(db, project_id)


@router.get("/{project_id}/members/page", response_model=Page[ProjectMemberResponse])
async def get_members_page(
    project_id: uuid.UUID,
    q: str | None = Query(None, max_length=100),
    page: PageParams = Depends(page_params),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """A page of the project members by name; q matches name or email."""
    await get_project_access(project_id, db, current_user)
    items, total = await project_manager.members_page(
        db, project_id, q, page.limit, page.offset
    )
    return {"items": items, "total": total}


@router.post("/{project_id}/members", response_model=ProjectMemberResponse)
async def add_member(
    project_id: uuid.UUID,
    member_in: ProjectMemberCreate,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """Add a member to the project. Owner or PM only."""
    project = await get_project_pm_access(project_id, db, current_user)

    existing = await project_manager.get_member(db, project_id, member_in.user_id)
    if existing:
        raise HTTPException(status_code=400, detail="project.member_exists")

    user = await user_manager.get(db, member_in.user_id)
    if not user:
        raise HTTPException(status_code=404, detail="user.not_found")

    await project_manager.validate_role(db, member_in.role_id, project.workspace_id)
    # Only a team workspace with members switched on takes members, and only
    # people already in it: anyone else would get an email and a notification
    # from a stranger's project.
    workspace = (
        await db.get(Workspace, project.workspace_id) if project.workspace_id else None
    )
    if (
        workspace is None
        or workspace.type == "personal"
        or not feature_on(workspace, "enable_members")
    ):
        raise HTTPException(status_code=400, detail="project.members_disabled")
    if not await project_manager.is_workspace_member(
        db, project.workspace_id, member_in.user_id
    ):
        raise HTTPException(status_code=400, detail="project.user_not_in_workspace")

    result = await project_manager.add_member(
        db, project_id, member_in.user_id, member_in.project_role, member_in.role_id
    )
    await project_events.emit(
        db,
        background_tasks,
        "project.member_added",
        project,
        actor=current_user,
        extra={"target_user_id": member_in.user_id, "target_user_name": user.full_name},
    )
    return result


@router.delete(
    "/{project_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT
)
async def remove_member(
    project_id: uuid.UUID,
    user_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """Remove a member from the project. Owner or PM only."""
    project = await get_project_pm_access(project_id, db, current_user)

    if user_id == project.owner_id:
        raise HTTPException(status_code=400, detail="project.cannot_remove_owner")

    user = await db.get(User, user_id)
    removed = await project_manager.remove_member(db, project_id, user_id)
    if not removed:
        raise HTTPException(status_code=404, detail="project.member_not_found")

    await project_events.emit(
        db,
        background_tasks,
        "project.member_removed",
        project,
        actor=current_user,
        extra={
            "target_user_id": user_id,
            "target_user_name": user.full_name if user else "Unknown",
        },
    )


@router.put("/{project_id}/members/{user_id}", response_model=ProjectMemberResponse)
async def update_member(
    project_id: uuid.UUID,
    user_id: uuid.UUID,
    member_in: ProjectMemberUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """Update a project member.
    - Any user may update their own telegram_thread_id.
    - Only the PM/owner may change roles.
    """
    project = await get_project_access(project_id, db, current_user)

    member = await project_manager.get_member(db, project_id, user_id)
    if not member:
        raise HTTPException(status_code=404, detail="project.member_not_found")

    update_data = member_in.model_dump(exclude_unset=True)

    # Without PM rights a user may only change their own telegram_thread_id;
    # everything else (project_role, role_id, ...) needs the owner or a PM
    self_service = current_user.id == user_id and set(update_data) <= {
        "telegram_thread_id"
    }
    if not self_service:
        await get_project_pm_access(project_id, db, current_user)

    if "role_id" in update_data:
        await project_manager.validate_role(
            db, update_data["role_id"], project.workspace_id
        )

    return await project_manager.update_member(db, member, update_data)
