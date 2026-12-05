import uuid
from datetime import UTC

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.base_manager import BaseManager
from app.core.text_search import contains_text, escape_like
from app.models.project import Project, ProjectMember
from app.models.rbac import Role
from app.models.workspace import Workspace, WorkspaceMember
from app.modules.projects.schemas import ProjectCreate, ProjectUpdate


# Days a deleted project stays in the trash before it is deleted for good
TRASH_DAYS = 30


class ProjectManager(BaseManager[Project, ProjectCreate, ProjectUpdate]):
    @staticmethod
    def _visible_ids(user_id: uuid.UUID, workspace_id: uuid.UUID | None = None):
        """Ids of the live projects the user can see: owns, is a member of, or
        through their workspace."""
        query = (
            select(Project.id)
            .outerjoin(
                ProjectMember,
                and_(
                    Project.id == ProjectMember.project_id,
                    ProjectMember.is_deleted.is_(False),
                ),
            )
            .outerjoin(
                WorkspaceMember,
                and_(
                    Project.workspace_id == WorkspaceMember.workspace_id,
                    WorkspaceMember.is_deleted.is_(False),
                ),
            )
            .outerjoin(Workspace, Project.workspace_id == Workspace.id)
            .where(
                Project.is_deleted.is_(False),
                (Project.owner_id == user_id)
                | (ProjectMember.user_id == user_id)
                | (WorkspaceMember.user_id == user_id)
                | (Workspace.owner_id == user_id),
            )
        )
        if workspace_id:
            query = query.where(Project.workspace_id == workspace_id)
        return query

    @staticmethod
    def _with_members_query(*conds):
        return (
            select(Project)
            .options(
                selectinload(Project.memberships).selectinload(ProjectMember.user),
                selectinload(Project.memberships).selectinload(ProjectMember.role),
            )
            .where(*conds)
            .order_by(Project.created_at.desc(), Project.id)
        )

    async def _attach_members(self, db: AsyncSession, projects: list[Project]) -> None:
        """member_count and the live members, for the project cards."""
        project_ids = [p.id for p in projects]
        counts_map: dict[uuid.UUID, int] = {}
        if project_ids:
            counts_res = await db.execute(
                select(ProjectMember.project_id, func.count(ProjectMember.user_id))
                .where(
                    ProjectMember.project_id.in_(project_ids),
                    ProjectMember.is_deleted.is_(False),
                )
                .group_by(ProjectMember.project_id)
            )
            counts_map = {r[0]: r[1] for r in counts_res.all()}
        for p in projects:
            setattr(p, "member_count", counts_map.get(p.id, 0))
            setattr(p, "members", [m for m in p.memberships if not m.is_deleted])

    async def get_projects_for_user(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        workspace_id: uuid.UUID | None = None,
    ) -> list[Project]:
        """Every project the user can see, newest first."""
        result = await db.execute(
            self._with_members_query(
                Project.id.in_(self._visible_ids(user_id, workspace_id))
            )
        )
        projects = list(result.scalars().all())
        await self._attach_members(db, projects)
        return projects

    async def page_for_user(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        workspace_id: uuid.UUID | None,
        status_filter: str,
        q: str | None,
        limit: int,
        offset: int,
    ) -> dict:
        """A page of the projects the user can see, newest first, plus how many
        are active and archived (for the tabs). q matches the name."""
        visible = Project.id.in_(self._visible_ids(user_id, workspace_id))
        conds = [visible]
        if q and q.strip():
            conds.append(contains_text(Project.name, q.strip()))
        archived = Project.status == "archived"
        counts = (
            await db.execute(
                select(
                    func.count(Project.id).filter(~archived),
                    func.count(Project.id).filter(archived),
                ).where(*conds)
            )
        ).one()
        if status_filter == "active":
            conds.append(~archived)
        elif status_filter == "archived":
            conds.append(archived)
        total = await db.scalar(select(func.count(Project.id)).where(*conds)) or 0
        result = await db.execute(
            self._with_members_query(*conds).limit(limit).offset(offset)
        )
        projects = list(result.scalars().all())
        await self._attach_members(db, projects)
        return {
            "items": projects,
            "total": total,
            "active_count": counts[0],
            "archived_count": counts[1],
        }

    async def attach_member_count(self, db: AsyncSession, project: Project) -> Project:
        from sqlalchemy import func, select

        count = await db.scalar(
            select(func.count(ProjectMember.user_id)).where(
                ProjectMember.project_id == project.id,
                ProjectMember.is_deleted.is_(False),
            )
        )
        setattr(project, "member_count", count)
        setattr(
            project, "members", [m for m in project.memberships if not m.is_deleted]
        )
        return project

    async def get_project_for_user(
        self, db: AsyncSession, project_id: uuid.UUID, user_id: uuid.UUID
    ) -> Project | None:
        query = (
            select(Project)
            .options(
                selectinload(Project.memberships).selectinload(ProjectMember.user),
                selectinload(Project.memberships).selectinload(ProjectMember.role),
            )
            .outerjoin(
                ProjectMember,
                and_(
                    Project.id == ProjectMember.project_id,
                    ProjectMember.is_deleted.is_(False),
                ),
            )
            .outerjoin(
                WorkspaceMember,
                and_(
                    Project.workspace_id == WorkspaceMember.workspace_id,
                    WorkspaceMember.is_deleted.is_(False),
                ),
            )
            .outerjoin(Workspace, Project.workspace_id == Workspace.id)
            .where(
                Project.id == project_id,
                Project.is_deleted.is_(False),
                (
                    (Project.owner_id == user_id)
                    | (ProjectMember.user_id == user_id)
                    | (WorkspaceMember.user_id == user_id)
                    | (Workspace.owner_id == user_id)
                ),
            )
            .distinct()
        )
        result = await db.execute(query)
        return result.scalars().first()

    async def get_member(
        self, db: AsyncSession, project_id: uuid.UUID, user_id: uuid.UUID
    ) -> ProjectMember | None:
        query = select(ProjectMember).where(
            ProjectMember.project_id == project_id,
            ProjectMember.user_id == user_id,
            ProjectMember.is_deleted.is_(False),
        )
        return (await db.execute(query)).scalars().first()

    async def is_workspace_member(
        self, db: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID
    ) -> bool:
        """The workspace owner or an active (not removed) workspace member."""
        owner_id = await db.scalar(
            select(Workspace.owner_id).where(Workspace.id == workspace_id)
        )
        if owner_id == user_id:
            return True
        member = await db.scalar(
            select(WorkspaceMember.user_id).where(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.user_id == user_id,
                WorkspaceMember.is_deleted.is_(False),
            )
        )
        return member is not None

    async def validate_role(
        self, db: AsyncSession, role_id: uuid.UUID | None, workspace_id: uuid.UUID
    ) -> None:
        """A project member may only get a live project role of this workspace (or a system one)."""
        if role_id is None:
            return
        role = await db.scalar(
            select(Role).where(Role.id == role_id, Role.is_deleted.is_(False))
        )
        if (
            not role
            or role.scope != "project"
            or not (role.is_system_default or role.workspace_id == workspace_id)
        ):
            raise HTTPException(status_code=400, detail="project.invalid_role")

    async def trashed_for_user(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        workspace_id: uuid.UUID | None = None,
    ) -> list[Project]:
        """Projects in the trash that this user may restore or delete for good:
        their own, or any in a workspace they administer. Newest first."""
        from datetime import datetime, timedelta

        from app.modules.rbac.manager import rbac_manager

        since = datetime.now(UTC) - timedelta(days=TRASH_DAYS)
        query = select(Project).where(
            Project.is_deleted.is_(True), Project.deleted_at >= since
        )
        if workspace_id:
            query = query.where(Project.workspace_id == workspace_id)
        projects = (
            (await db.execute(query.order_by(Project.deleted_at.desc())))
            .scalars()
            .all()
        )
        admin_of: dict[uuid.UUID, bool] = {}
        allowed = []
        for p in projects:
            if p.owner_id == user_id:
                allowed.append(p)
                continue
            if p.workspace_id is None:
                continue
            if p.workspace_id not in admin_of:
                admin_of[
                    p.workspace_id
                ] = await rbac_manager._check_workspace_admin_access(
                    db, user_id, p.workspace_id
                )
            if admin_of[p.workspace_id]:
                allowed.append(p)
        return allowed

    async def purge_expired_trash(self, db: AsyncSession) -> int:
        """Delete for good the projects that have been in the trash TRASH_DAYS
        days. The database removes their tasks, sprints, phases... (ON DELETE CASCADE)."""
        from datetime import datetime, timedelta

        from sqlalchemy import delete

        from app.modules.notifications import service as notification_service

        cutoff = datetime.now(UTC) - timedelta(days=TRASH_DAYS)
        result = await db.execute(
            delete(Project)
            .where(Project.is_deleted.is_(True), Project.deleted_at < cutoff)
            .returning(Project.id)
        )
        purged = list(result.scalars().all())
        await db.commit()
        # their notifications live in worker.notify's own database
        for project_id in purged:
            await notification_service.delete_for_project(project_id)
        return len(purged)

    async def soft_delete(
        self, db: AsyncSession, project: Project, user_id: uuid.UUID
    ) -> None:
        """Mark the project deleted instead of removing it with all its tasks."""
        from datetime import datetime

        project.is_deleted = True
        project.deleted_at = datetime.now(UTC)
        project.deleted_by = user_id
        await db.flush()

    async def create_project_with_owner(
        self, db: AsyncSession, obj_in: ProjectCreate, owner_id: uuid.UUID
    ) -> Project:
        project = Project(**obj_in.model_dump(), owner_id=owner_id)
        db.add(project)
        await db.flush()

        member = ProjectMember(
            project_id=project.id, user_id=owner_id, project_role="project_manager"
        )
        db.add(member)
        await db.flush()
        await db.refresh(project)
        return project

    async def add_member(
        self,
        db: AsyncSession,
        project_id: uuid.UUID,
        user_id: uuid.UUID,
        project_role: str,
        role_id: uuid.UUID | None = None,
    ) -> ProjectMember | None:
        member = await db.scalar(
            select(ProjectMember).where(
                ProjectMember.project_id == project_id, ProjectMember.user_id == user_id
            )
        )
        if member:  # soft-deleted earlier: reactivate instead of a duplicate key
            member.is_deleted = False
            member.deleted_at = None
            member.telegram_thread_id = None
            member.project_role = project_role
            member.role_id = role_id
        else:
            member = ProjectMember(
                project_id=project_id,
                user_id=user_id,
                project_role=project_role,
                role_id=role_id,
            )
            db.add(member)
        await db.flush()

        # Eager load user relationship for response
        query = (
            select(ProjectMember)
            .options(selectinload(ProjectMember.user), selectinload(ProjectMember.role))
            .where(
                ProjectMember.project_id == project_id,
                ProjectMember.user_id == user_id,
            )
        )
        result = await db.execute(query)
        return result.scalars().first()

    async def get_all_members(
        self, db: AsyncSession, project_id: uuid.UUID
    ) -> list[ProjectMember]:
        query = (
            select(ProjectMember)
            .options(selectinload(ProjectMember.user), selectinload(ProjectMember.role))
            .where(
                ProjectMember.project_id == project_id,
                ProjectMember.is_deleted.is_(False),
            )
        )
        result = await db.execute(query)
        return list(result.scalars().all())

    async def members_page(
        self,
        db: AsyncSession,
        project_id: uuid.UUID,
        q: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[ProjectMember], int]:
        """A page of the project members by name; q matches name or email."""
        from app.models.user import User

        conds = [
            ProjectMember.project_id == project_id,
            ProjectMember.is_deleted.is_(False),
        ]
        if q and q.strip():
            text = q.strip()
            conds.append(
                or_(
                    contains_text(User.full_name, text),
                    User.email.ilike(f"%{escape_like(text)}%", escape="\\"),
                )
            )
        base = (
            select(ProjectMember)
            .join(User, User.id == ProjectMember.user_id)
            .where(*conds)
        )
        total = (
            await db.scalar(
                select(func.count(ProjectMember.user_id))
                .join(User, User.id == ProjectMember.user_id)
                .where(*conds)
            )
            or 0
        )
        rows = await db.execute(
            base.options(
                selectinload(ProjectMember.user), selectinload(ProjectMember.role)
            )
            .order_by(User.full_name, User.id)
            .limit(limit)
            .offset(offset)
        )
        return list(rows.scalars().all()), total

    async def update_member(
        self, db: AsyncSession, member: ProjectMember, obj_in: dict
    ) -> ProjectMember | None:
        for field, value in obj_in.items():
            setattr(member, field, value)
        await db.flush()

        query = (
            select(ProjectMember)
            .options(selectinload(ProjectMember.user), selectinload(ProjectMember.role))
            .where(
                ProjectMember.project_id == member.project_id,
                ProjectMember.user_id == member.user_id,
            )
        )
        result = await db.execute(query)
        return result.scalars().first()

    async def remove_member(
        self, db: AsyncSession, project_id: uuid.UUID, user_id: uuid.UUID
    ) -> bool:
        member = await self.get_member(db, project_id, user_id)
        if not member:
            return False
        await db.delete(member)
        from app.modules.projects.membership import unassign_open_tasks

        await unassign_open_tasks(db, user_id, [project_id])
        await db.flush()
        return True


project_manager = ProjectManager(Project)
