"""What the system admin sees across every workspace: an overview, a
workspace's detail, and every project."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.text_search import contains_text, escape_like
from app.models.project import Project
from app.models.rbac import Role
from app.models.task import Task
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember


async def _count(db: AsyncSession, stmt) -> int:
    return await db.scalar(stmt) or 0


async def overview(db: AsyncSession) -> dict:
    now = datetime.now(UTC)
    week_ago = now - timedelta(days=7)
    users = func.count(User.id)
    live_task = (Task.is_deleted.is_(False), Project.is_deleted.is_(False))
    tasks = select(func.count(Task.id)).join(Project, Project.id == Task.project_id)
    recent = await db.scalars(select(User).order_by(User.created_at.desc()).limit(5))
    return {
        "users": {
            "total": await _count(db, select(users)),
            "active": await _count(db, select(users).where(User.is_active.is_(True))),
            "blocked": await _count(db, select(users).where(User.is_active.is_(False))),
            "admins": await _count(
                db, select(users).where(User.system_role == "admin")
            ),
            "new_7d": await _count(
                db, select(users).where(User.created_at >= week_ago)
            ),
            # signed in or refreshed a session in the last 7 days
            "active_7d": await _count(
                db, select(users).where(User.last_login_at >= week_ago)
            ),
        },
        "workspaces": {
            "total": await _count(db, select(func.count(Workspace.id))),
            "team": await _count(
                db, select(func.count(Workspace.id)).where(Workspace.type == "team")
            ),
            "personal": await _count(
                db,
                select(func.count(Workspace.id)).where(Workspace.type == "personal"),
            ),
            "archived": await _count(
                db,
                select(func.count(Workspace.id)).where(
                    Workspace.archived_at.is_not(None)
                ),
            ),
        },
        "projects": {
            "total": await _count(
                db,
                select(func.count(Project.id)).where(Project.is_deleted.is_(False)),
            ),
            "archived": await _count(
                db,
                select(func.count(Project.id)).where(
                    Project.is_deleted.is_(False), Project.status == "archived"
                ),
            ),
        },
        "tasks": {
            "total": await _count(db, tasks.where(*live_task)),
            "done": await _count(db, tasks.where(*live_task, Task.status == "done")),
            "overdue": await _count(
                db,
                tasks.where(
                    *live_task,
                    Task.status != "done",
                    Task.deadline.is_not(None),
                    Task.deadline < now,
                ),
            ),
            "created_7d": await _count(
                db, tasks.where(*live_task, Task.created_at >= week_ago)
            ),
        },
        "recent_users": [
            {
                "id": u.id,
                "full_name": u.full_name,
                "email": u.email,
                "created_at": u.created_at,
            }
            for u in recent.all()
        ],
    }


async def workspace_detail(db: AsyncSession, workspace_id: UUID) -> dict:
    ws = await db.get(Workspace, workspace_id)
    if not ws:
        raise HTTPException(status_code=404, detail="workspace.not_found")
    owner = await db.get(User, ws.owner_id)
    members = (
        await db.execute(
            select(User, Role.name)
            .join(WorkspaceMember, WorkspaceMember.user_id == User.id)
            .outerjoin(Role, Role.id == WorkspaceMember.role_id)
            .where(
                WorkspaceMember.workspace_id == ws.id,
                WorkspaceMember.is_deleted.is_(False),
                WorkspaceMember.user_id != ws.owner_id,
            )
            .order_by(User.full_name)
        )
    ).all()
    task_counts = dict(
        (
            await db.execute(
                select(Task.project_id, func.count(Task.id))
                .join(Project, Project.id == Task.project_id)
                .where(Project.workspace_id == ws.id, Task.is_deleted.is_(False))
                .group_by(Task.project_id)
            )
        ).all()
    )
    projects = await db.scalars(
        select(Project)
        .where(Project.workspace_id == ws.id, Project.is_deleted.is_(False))
        .order_by(Project.created_at.desc())
    )
    return {
        "id": ws.id,
        "name": ws.name,
        "type": ws.type,
        "archived_at": ws.archived_at,
        "created_at": ws.created_at,
        "owner": _person(owner, "owner") if owner else None,
        "members": [_person(u, role or "Workspace Member") for u, role in members],
        "projects": [
            {
                "id": p.id,
                "name": p.name,
                "status": p.status,
                "methodology": p.methodology,
                "tasks_count": task_counts.get(p.id, 0),
                "created_at": p.created_at,
            }
            for p in projects.all()
        ],
    }


def _person(user: User, role: str) -> dict:
    return {
        "id": user.id,
        "full_name": user.full_name,
        "email": user.email,
        "role": role,
        "is_active": user.is_active,
    }


async def list_projects(
    db: AsyncSession,
    q: str | None = None,
    status_filter: str = "all",
    limit: int | None = 20,
    offset: int = 0,
    ids: list[UUID] | None = None,
) -> tuple[list[dict], int]:
    """A page of projects (not in the trash), newest first; q matches the
    project, its workspace, or its owner's name or email."""
    conds = [Project.is_deleted.is_(False)]
    if ids is not None:
        conds.append(Project.id.in_(ids))
    if q and q.strip():
        text = q.strip()
        conds.append(
            or_(
                contains_text(Project.name, text),
                contains_text(Workspace.name, text),
                contains_text(User.full_name, text),
                User.email.ilike(f"%{escape_like(text)}%", escape="\\"),
            )
        )
    if status_filter == "active":
        conds.append(Project.status != "archived")
    elif status_filter == "archived":
        conds.append(Project.status == "archived")

    def joined(stmt):
        return stmt.outerjoin(
            Workspace, Workspace.id == Project.workspace_id
        ).outerjoin(User, User.id == Project.owner_id)

    total = (
        await db.scalar(
            joined(select(func.count(Project.id)).select_from(Project)).where(*conds)
        )
        or 0
    )
    page = joined(select(Project, Workspace, User)).where(*conds)
    page = page.order_by(Project.created_at.desc(), Project.id)
    if limit is not None:
        page = page.limit(limit).offset(offset)
    rows = (await db.execute(page)).all()
    page_ids = [p.id for p, _, _ in rows]
    counts: dict = {}
    if page_ids:
        for project_id, done, count in (
            await db.execute(
                select(
                    Task.project_id,
                    func.count(Task.id).filter(Task.status == "done"),
                    func.count(Task.id),
                )
                .where(Task.project_id.in_(page_ids), Task.is_deleted.is_(False))
                .group_by(Task.project_id)
            )
        ).all():
            counts[project_id] = (done, count)
    items = [
        {
            "id": p.id,
            "name": p.name,
            "status": p.status,
            "methodology": p.methodology,
            "workspace_id": p.workspace_id,
            "workspace_name": ws.name if ws else "",
            "workspace_archived": bool(ws and ws.archived_at),
            "owner_name": owner.full_name if owner else "",
            "owner_email": owner.email if owner else "",
            "tasks_done": counts.get(p.id, (0, 0))[0],
            "tasks_count": counts.get(p.id, (0, 0))[1],
            "created_at": p.created_at,
        }
        for p, ws, owner in rows
    ]
    return items, total
