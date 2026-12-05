import uuid
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.text_search import contains_text, escape_like
from app.models.project import Project
from app.models.task import Task
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.modules.admin import audit
from app.modules.auth.security import get_password_hash


class AdminManager:
    async def update_user_role(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        role: str,
        actor_id: uuid.UUID | None = None,
        actor: User | None = None,
    ) -> User:
        user = await db.get(User, user_id)
        if not user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="admin.user_not_found"
            )

        # An admin cannot remove their own rights (the system always keeps an admin)
        if user_id == actor_id and role != "admin":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="admin.cannot_modify_self",
            )

        if actor is not None and user.system_role != role:
            audit.record(
                db,
                actor,
                "user.role",
                "user",
                user.id,
                user.email,
                before=user.system_role,
                after=role,
            )
        user.system_role = role
        await db.commit()
        await db.refresh(user)
        return user

    async def update_user_status(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        is_active: bool,
        actor_id: uuid.UUID | None = None,
        actor: User | None = None,
    ) -> User:
        user = await db.get(User, user_id)
        if not user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="admin.user_not_found"
            )

        if user_id == actor_id and not is_active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="admin.cannot_modify_self",
            )

        if actor is not None and user.is_active != is_active:
            audit.record(
                db,
                actor,
                "user.status",
                "user",
                user.id,
                user.email,
                after="active" if is_active else "blocked",
            )
        user.is_active = is_active
        await db.commit()
        await db.refresh(user)
        return user

    async def list_users(
        self,
        db: AsyncSession,
        q: str | None = None,
        status_filter: str = "all",
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[User], int]:
        """A page of users, newest first; q matches name or email."""
        conds = []
        if q and q.strip():
            conds.append(
                or_(
                    contains_text(User.full_name, q.strip()),
                    User.email.ilike(f"%{escape_like(q.strip())}%", escape="\\"),
                )
            )
        if status_filter == "active":
            conds.append(User.is_active.is_(True))
        elif status_filter == "blocked":
            conds.append(User.is_active.is_(False))
        total = await db.scalar(select(func.count(User.id)).where(*conds)) or 0
        rows = await db.scalars(
            select(User)
            .where(*conds)
            .order_by(User.created_at.desc(), User.id)
            .limit(limit)
            .offset(offset)
        )
        return list(rows.all()), total

    async def list_workspaces(
        self,
        db: AsyncSession,
        q: str | None = None,
        status_filter: str = "all",
        limit: int | None = 20,
        offset: int = 0,
        ids: list[uuid.UUID] | None = None,
    ) -> tuple[list[dict], int]:
        """A page of workspaces, newest first, with their counts; q matches the
        workspace name or the owner's name or email."""
        conds = []
        if ids is not None:
            conds.append(Workspace.id.in_(ids))
        if q and q.strip():
            text = q.strip()
            conds.append(
                or_(
                    contains_text(Workspace.name, text),
                    contains_text(User.full_name, text),
                    User.email.ilike(f"%{escape_like(text)}%", escape="\\"),
                )
            )
        if status_filter == "active":
            conds.append(Workspace.archived_at.is_(None))
        elif status_filter == "archived":
            conds.append(Workspace.archived_at.is_not(None))
        base = select(Workspace, User).outerjoin(User, User.id == Workspace.owner_id)
        total = (
            await db.scalar(
                select(func.count(Workspace.id))
                .select_from(Workspace)
                .outerjoin(User, User.id == Workspace.owner_id)
                .where(*conds)
            )
            or 0
        )
        page = base.where(*conds).order_by(Workspace.created_at.desc(), Workspace.id)
        if limit is not None:
            page = page.limit(limit).offset(offset)
        rows = (await db.execute(page)).all()
        if not rows:
            return [], total
        ws_ids = [w.id for w, _ in rows]

        p_counts = dict(
            (
                await db.execute(
                    select(Project.workspace_id, func.count(Project.id))
                    .where(
                        Project.workspace_id.in_(ws_ids), Project.is_deleted.is_(False)
                    )
                    .group_by(Project.workspace_id)
                )
            ).all()
        )
        t_counts = dict(
            (
                await db.execute(
                    select(Project.workspace_id, func.count(Task.id))
                    .join(Project, Project.id == Task.project_id)
                    .where(
                        Project.workspace_id.in_(ws_ids),
                        Task.is_deleted.is_(False),
                        Project.is_deleted.is_(False),
                    )
                    .group_by(Project.workspace_id)
                )
            ).all()
        )
        # live members besides the owner (who has no member row of their own)
        m_counts = dict(
            (
                await db.execute(
                    select(
                        WorkspaceMember.workspace_id,
                        func.count(WorkspaceMember.user_id),
                    )
                    .join(Workspace, Workspace.id == WorkspaceMember.workspace_id)
                    .where(
                        WorkspaceMember.workspace_id.in_(ws_ids),
                        WorkspaceMember.is_deleted.is_(False),
                        WorkspaceMember.user_id != Workspace.owner_id,
                    )
                    .group_by(WorkspaceMember.workspace_id)
                )
            ).all()
        )
        # everyone keeps one live personal workspace: tell the page which one
        owners = {w.owner_id for w, _ in rows if w.type == "personal"}
        live_personal = (
            dict(
                (
                    await db.execute(
                        select(Workspace.owner_id, func.count(Workspace.id))
                        .where(
                            Workspace.owner_id.in_(owners),
                            Workspace.type == "personal",
                            Workspace.archived_at.is_(None),
                        )
                        .group_by(Workspace.owner_id)
                    )
                ).all()
            )
            if owners
            else {}
        )
        out = [
            {
                "id": w.id,
                "name": w.name,
                "type": w.type,
                "owner_id": w.owner_id,
                "owner_name": owner.full_name if owner else "",
                "owner_email": owner.email if owner else "",
                "projects_count": p_counts.get(w.id, 0),
                "tasks_count": t_counts.get(w.id, 0),
                "members_count": m_counts.get(w.id, 0) + 1,
                "is_last_personal": w.type == "personal"
                and w.archived_at is None
                and live_personal.get(w.owner_id, 0) <= 1,
                "archived_at": w.archived_at,
                "created_at": w.created_at,
            }
            for w, owner in rows
        ]
        return out, total

    async def update_user_profile(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        full_name: str | None = None,
        email: str | None = None,
        actor: User | None = None,
    ) -> User:
        user = await db.get(User, user_id)
        if not user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="admin.user_not_found"
            )
        if full_name is not None:
            user.full_name = full_name
        if email is not None:
            existing = await db.scalar(
                select(User).where(
                    func.lower(User.email) == email.lower(), User.id != user_id
                )
            )
            if existing:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT, detail="admin.email_exists"
                )
            user.email = email
        if actor is not None:
            audit.record(
                db,
                actor,
                "user.profile",
                "user",
                user.id,
                user.email,
                full_name=full_name,
                email=email,
            )
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="admin.email_exists"
            )
        await db.refresh(user)
        return user

    async def reset_user_password(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        new_password: str,
        actor: User | None = None,
    ) -> User:
        user = await db.get(User, user_id)
        if not user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="admin.user_not_found"
            )

        user.password_hash = get_password_hash(new_password)
        # an admin reset signs out the account's sessions, like a reset by email
        user.password_changed_at = datetime.now(UTC)
        if actor is not None:  # never the password itself
            audit.record(db, actor, "user.password_reset", "user", user.id, user.email)
        await db.commit()
        await db.refresh(user)
        return user


admin_manager = AdminManager()
