import logging

from sqlalchemy.exc import IntegrityError, OperationalError

logger = logging.getLogger(__name__)
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.text_search import contains_text, escape_like
from app.models.project import Project, ProjectMember
from app.models.rbac import Role
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceInvitation, WorkspaceMember
from app.modules.rbac.manager import rbac_manager
from app.modules.workspaces.lifecycle import ensure_workspace_active
from app.modules.workspaces.schemas import (
    WorkspaceCreate,
    WorkspaceMemberInvite,
    WorkspaceMemberUpdate,
    WorkspaceUpdate,
)


class WorkspaceManager:
    async def _check_workspace_owner(
        self, db: AsyncSession, workspace_id: UUID, user_id: UUID
    ) -> Workspace:
        ws = await db.get(Workspace, workspace_id)
        if not ws:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="workspace.not_found"
            )
        if ws.owner_id != user_id:
            # Check if user has workspace.admin permission via RBAC manager
            has_admin = await rbac_manager.check_permission(
                db, user_id, "workspace.admin", workspace_id=workspace_id
            )
            if not has_admin:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="workspace.owner_or_admin_required",
                )
        return ws

    async def _validate_role(
        self, db: AsyncSession, role_id, workspace_id: UUID
    ) -> None:
        """A live workspace-scoped role of this workspace, or a system one."""
        if role_id is None:
            return
        role = await db.scalar(
            select(Role).where(Role.id == role_id, Role.is_deleted.is_(False))
        )
        if (
            not role
            or role.scope != "workspace"
            or not (role.is_system_default or role.workspace_id == workspace_id)
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="workspace.invalid_role"
            )

    @staticmethod
    def _check_target_member(ws: Workspace, user_id: UUID, current_user: User) -> None:
        """Admins cannot change or remove the owner, nor themselves."""
        if user_id == ws.owner_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="workspace.cannot_modify_owner",
            )
        if user_id == current_user.id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="workspace.cannot_modify_self",
            )

    async def list_workspaces(
        self, db: AsyncSession, current_user: User
    ) -> list[Workspace]:
        # Workspace ids of the projects the user is a member of
        proj_stmt = (
            select(Project.workspace_id)
            .outerjoin(
                ProjectMember,
                and_(
                    ProjectMember.project_id == Project.id,
                    ProjectMember.user_id == current_user.id,
                    ProjectMember.is_deleted.is_(False),
                ),
            )
            .where(
                (Project.owner_id == current_user.id)
                | (ProjectMember.user_id == current_user.id),
                Project.is_deleted.is_(False),
            )
            .distinct()
        )

        result = await db.execute(proj_stmt)
        workspace_ids = [r for r in result.scalars().all() if r is not None]

        # Workspace ids where the user is a WorkspaceMember
        ws_mem_stmt = select(WorkspaceMember.workspace_id).where(
            WorkspaceMember.user_id == current_user.id,
            WorkspaceMember.is_deleted.is_(False),
        )
        ws_mem_res = await db.execute(ws_mem_stmt)
        workspace_ids.extend([r for r in ws_mem_res.scalars().all() if r is not None])

        # Those workspaces, or the ones the user owns
        stmt = (
            select(Workspace)
            .where(
                (Workspace.owner_id == current_user.id)
                | (Workspace.id.in_(workspace_ids))
            )
            .order_by(Workspace.created_at.desc())
        )

        res = await db.execute(stmt)
        return list(res.scalars().all())

    async def create_workspace(
        self, db: AsyncSession, ws_in: WorkspaceCreate, current_user: User
    ) -> Workspace:
        if ws_in.type == "team":
            default_settings = {
                "enable_members": True,
                "enable_sprint": True,
                "enable_epics": True,
                "enable_story_points": True,
                "enable_workload": True,
                "enable_automation": True,
                "enable_ai": True,
                "enable_time_tracking": True,
                "enable_calendar": True,
                "theme": "glass",
            }
        else:
            default_settings = {
                "enable_members": False,
                "enable_sprint": False,
                "enable_epics": False,
                "enable_story_points": False,
                "enable_workload": False,
                "enable_automation": False,
                "enable_ai": True,
                "enable_time_tracking": False,
                "enable_calendar": True,
                "theme": "minimal",
            }

        settings_dict = (
            ws_in.settings.model_dump() if ws_in.settings else default_settings
        )

        db_ws = Workspace(
            name=ws_in.name,
            type=ws_in.type,
            owner_id=current_user.id,
            settings=settings_dict,
        )

        try:
            db.add(db_ws)
            await db.commit()
            await db.refresh(db_ws)
            return db_ws
        except IntegrityError as e:
            await db.rollback()
            logger.warning("Integrity violation: %s", e.orig)
            raise HTTPException(status_code=409, detail="domain.conflict_error")
        except OperationalError:
            await db.rollback()
            logger.exception("DB operational error")
            raise HTTPException(status_code=503, detail="server.db_unavailable")
        except Exception:
            await db.rollback()
            logger.exception("Unexpected error")
            raise

    async def get_workspace(
        self, db: AsyncSession, workspace_id: UUID, current_user: User
    ) -> Workspace:
        ws = await db.get(Workspace, workspace_id)
        if not ws:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="workspace.not_found"
            )

        if ws.owner_id != current_user.id:
            ws_mem_stmt = select(WorkspaceMember).where(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.user_id == current_user.id,
                WorkspaceMember.is_deleted.is_(False),
            )
            ws_mem_res = await db.execute(ws_mem_stmt)
            if not ws_mem_res.scalar_one_or_none():
                proj_stmt = (
                    select(Project)
                    .outerjoin(
                        ProjectMember,
                        and_(
                            ProjectMember.project_id == Project.id,
                            ProjectMember.user_id == current_user.id,
                            ProjectMember.is_deleted.is_(False),
                        ),
                    )
                    .where(
                        Project.workspace_id == workspace_id,
                        (Project.owner_id == current_user.id)
                        | (ProjectMember.user_id == current_user.id),
                        Project.is_deleted.is_(False),
                    )
                    .limit(1)
                )

                proj_result = await db.execute(proj_stmt)
                if not proj_result.scalar_one_or_none():
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="workspace.access_denied",
                    )

        return ws

    async def update_workspace(
        self,
        db: AsyncSession,
        workspace_id: UUID,
        ws_in: WorkspaceUpdate,
        current_user: User,
    ) -> Workspace:
        ws = await self._check_workspace_owner(db, workspace_id, current_user.id)
        ensure_workspace_active(ws)

        if ws_in.name is not None:
            ws.name = ws_in.name
        if ws_in.settings is not None:
            ws.settings = ws_in.settings.model_dump()

        try:
            await db.commit()
            await db.refresh(ws)
        except IntegrityError as e:
            await db.rollback()
            logger.warning("Integrity violation: %s", e.orig)
            raise HTTPException(status_code=409, detail="domain.conflict_error")
        except OperationalError:
            await db.rollback()
            logger.exception("DB operational error")
            raise HTTPException(status_code=503, detail="server.db_unavailable")
        except Exception:
            await db.rollback()
            logger.exception("Unexpected error")
            raise

        # Push workspace_updated to all members so other tabs/users react immediately
        await self._broadcast_workspace_update(db, workspace_id)
        return ws

    async def _broadcast_workspace_update(self, db: AsyncSession, workspace_id: UUID):
        """Publish workspace_updated to every member's personal notification channel."""
        try:
            import json as _json

            from app.modules.websocket.manager import _redis_pool

            if _redis_pool is None:
                return

            stmt = select(WorkspaceMember.user_id).where(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.is_deleted.is_(False),
            )
            result = await db.execute(stmt)
            user_ids = [str(row[0]) for row in result.all()]

            payload = _json.dumps(
                {
                    "action": "workspace_updated",
                    "workspace_id": str(workspace_id),
                }
            )
            for uid in user_ids:
                await _redis_pool.publish(f"notifications:{uid}", payload)
        except Exception as e:
            logger.warning("Failed to broadcast workspace update: %s", e)

    async def delete_workspace(
        self, db: AsyncSession, workspace_id: UUID, current_user: User
    ) -> None:
        ws = await self._check_workspace_owner(db, workspace_id, current_user.id)
        if ws.owner_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="workspace.owner_required"
            )
        await self.ensure_deletable(db, ws)

        try:
            await db.delete(ws)
            await db.commit()
        except IntegrityError as e:
            await db.rollback()
            logger.warning("Integrity violation: %s", e.orig)
            raise HTTPException(status_code=409, detail="domain.conflict_error")
        except OperationalError:
            await db.rollback()
            logger.exception("DB operational error")
            raise HTTPException(status_code=503, detail="server.db_unavailable")
        except Exception:
            await db.rollback()
            logger.exception("Unexpected error")
            raise

    async def ensure_deletable(self, db: AsyncSession, ws: Workspace) -> None:
        """Deleting cascades to every project and task: refused while projects
        remain. The owner keeps one live personal workspace."""
        live_projects = await db.scalar(
            select(func.count(Project.id)).where(
                Project.workspace_id == ws.id, Project.is_deleted.is_(False)
            )
        )
        if live_projects:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="workspace.not_empty"
            )
        if ws.type == "personal" and ws.archived_at is None:
            live_personal = await db.scalar(
                select(func.count(Workspace.id)).where(
                    Workspace.owner_id == ws.owner_id,
                    Workspace.type == "personal",
                    Workspace.archived_at.is_(None),
                )
            )
            if (live_personal or 0) <= 1:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="workspace.last_personal",
                )

    async def require_owner(
        self, db: AsyncSession, workspace_id: UUID, current_user: User
    ) -> Workspace:
        """Archiving, handing over and deleting are the owner's alone."""
        ws = await db.get(Workspace, workspace_id)
        if not ws:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="workspace.not_found"
            )
        if ws.owner_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="workspace.owner_required"
            )
        return ws

    async def summaries(self, db: AsyncSession, current_user: User) -> list[dict]:
        """The user's workspaces for the "My workspaces" page: owner, the
        user's role, project and member counts, archived or not."""
        workspaces = await self.list_workspaces(db, current_user)
        if not workspaces:
            return []
        ids = [w.id for w in workspaces]
        owners = {
            u.id: u
            for u in (
                await db.scalars(
                    select(User).where(User.id.in_({w.owner_id for w in workspaces}))
                )
            ).all()
        }
        projects = dict(
            (
                await db.execute(
                    select(Project.workspace_id, func.count(Project.id))
                    .where(Project.workspace_id.in_(ids), Project.is_deleted.is_(False))
                    .group_by(Project.workspace_id)
                )
            ).all()
        )
        owner_of = {w.id: w.owner_id for w in workspaces}
        members: dict = {}
        for ws_id, user_id in (
            await db.execute(
                select(WorkspaceMember.workspace_id, WorkspaceMember.user_id).where(
                    WorkspaceMember.workspace_id.in_(ids),
                    WorkspaceMember.is_deleted.is_(False),
                )
            )
        ).all():
            # the owner is counted once below (a handed-over workspace's new
            # owner still has their member row)
            if user_id != owner_of[ws_id]:
                members[ws_id] = members.get(ws_id, 0) + 1
        my_roles = dict(
            (
                await db.execute(
                    select(WorkspaceMember.workspace_id, Role.name)
                    .outerjoin(Role, Role.id == WorkspaceMember.role_id)
                    .where(
                        WorkspaceMember.workspace_id.in_(ids),
                        WorkspaceMember.user_id == current_user.id,
                        WorkspaceMember.is_deleted.is_(False),
                    )
                )
            ).all()
        )
        out = []
        for w in workspaces:
            owner = owners.get(w.owner_id)
            if w.owner_id == current_user.id:
                role = "owner"
            elif w.id in my_roles:
                role = my_roles[w.id] or "Workspace Member"
            else:
                role = "project_member"  # only through a project of it
            out.append(
                {
                    "id": w.id,
                    "name": w.name,
                    "type": w.type,
                    "owner_id": w.owner_id,
                    "owner_name": owner.full_name if owner else "",
                    "owner_email": owner.email if owner else "",
                    "my_role": role,
                    "members_count": members.get(w.id, 0) + 1,  # + the owner
                    "projects_count": projects.get(w.id, 0),
                    "archived_at": w.archived_at,
                    "created_at": w.created_at,
                }
            )
        return out

    async def get_workspace_members(
        self, db: AsyncSession, workspace_id: UUID, current_user: User
    ) -> list[WorkspaceMember]:
        # Validate access
        await self.get_workspace(db, workspace_id, current_user)

        stmt = (
            select(WorkspaceMember)
            .where(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.is_deleted.is_(False),
            )
            .options(
                selectinload(WorkspaceMember.user),
                selectinload(WorkspaceMember.role).selectinload(Role.permissions),
            )
            .execution_options(populate_existing=True)
        )

        res = await db.execute(stmt)
        return list(res.scalars().all())

    async def members_page(
        self,
        db: AsyncSession,
        workspace_id: UUID,
        current_user: User,
        q: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[WorkspaceMember], int]:
        """A page of the workspace members by name; q matches name or email."""
        await self.get_workspace(db, workspace_id, current_user)
        conds = [
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.is_deleted.is_(False),
        ]
        if q and q.strip():
            text = q.strip()
            conds.append(
                or_(
                    contains_text(User.full_name, text),
                    User.email.ilike(f"%{escape_like(text)}%", escape="\\"),
                )
            )
        total = (
            await db.scalar(
                select(func.count(WorkspaceMember.user_id))
                .join(User, User.id == WorkspaceMember.user_id)
                .where(*conds)
            )
            or 0
        )
        rows = await db.execute(
            select(WorkspaceMember)
            .join(User, User.id == WorkspaceMember.user_id)
            .where(*conds)
            .options(
                selectinload(WorkspaceMember.user),
                selectinload(WorkspaceMember.role).selectinload(Role.permissions),
            )
            .order_by(User.full_name, User.id)
            .limit(limit)
            .offset(offset)
            .execution_options(populate_existing=True)
        )
        return list(rows.scalars().all()), total

    async def get_workspace_invitations(
        self, db: AsyncSession, workspace_id: UUID, current_user: User
    ) -> list[WorkspaceInvitation]:
        await self._check_workspace_owner(db, workspace_id, current_user.id)

        stmt = (
            select(WorkspaceInvitation)
            .where(
                WorkspaceInvitation.workspace_id == workspace_id,
                WorkspaceInvitation.is_deleted.is_(False),
                WorkspaceInvitation.status == "pending",
            )
            .options(
                selectinload(WorkspaceInvitation.role).selectinload(Role.permissions)
            )
            .execution_options(populate_existing=True)
        )

        res = await db.execute(stmt)
        return list(res.scalars().all())

    async def invite_workspace_member(
        self,
        db: AsyncSession,
        workspace_id: UUID,
        invite_in: WorkspaceMemberInvite,
        current_user: User,
    ) -> dict[str, str]:
        ws = await self._check_workspace_owner(db, workspace_id, current_user.id)
        ensure_workspace_active(ws)
        if ws.type == "personal":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="workspace.personal_cannot_invite",
            )
        await self._validate_role(db, invite_in.role_id, workspace_id)

        user_stmt = select(User).where(User.email == invite_in.email)
        user = await db.scalar(user_stmt)

        if user:
            mem_stmt = select(WorkspaceMember).where(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.user_id == user.id,
            )
            mem = await db.scalar(mem_stmt)
            if mem:
                if mem.is_deleted:
                    mem.is_deleted = False
                    mem.deleted_at = None
                    mem.role_id = invite_in.role_id
                else:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="workspace.member_already_exists",
                    )
            else:
                new_mem = WorkspaceMember(
                    workspace_id=workspace_id,
                    user_id=user.id,
                    role_id=invite_in.role_id,
                )
                db.add(new_mem)
        else:
            inv = WorkspaceInvitation(
                workspace_id=workspace_id,
                email=invite_in.email,
                role_id=invite_in.role_id,
                token=secrets.token_urlsafe(32),
                expires_at=datetime.now(UTC) + timedelta(days=7),
            )
            db.add(inv)

        try:
            await db.commit()
            return {"status": "success", "message": "User invited successfully"}
        except IntegrityError as e:
            await db.rollback()
            logger.warning("Integrity violation: %s", e.orig)
            raise HTTPException(status_code=409, detail="domain.conflict_error")
        except OperationalError:
            await db.rollback()
            logger.exception("DB operational error")
            raise HTTPException(status_code=503, detail="server.db_unavailable")
        except Exception:
            await db.rollback()
            logger.exception("Unexpected error")
            raise

    async def update_workspace_member(
        self,
        db: AsyncSession,
        workspace_id: UUID,
        user_id: UUID,
        member_in: WorkspaceMemberUpdate,
        current_user: User,
    ) -> WorkspaceMember:
        ws = await self._check_workspace_owner(db, workspace_id, current_user.id)
        ensure_workspace_active(ws)
        self._check_target_member(ws, user_id, current_user)

        mem = await db.scalar(
            select(WorkspaceMember).where(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.user_id == user_id,
                WorkspaceMember.is_deleted.is_(False),
            )
        )
        if not mem:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="workspace.member_not_found",
            )

        await self._validate_role(db, member_in.role_id, workspace_id)
        mem.role_id = member_in.role_id

        try:
            await db.commit()
            # Refresh to load relations
            mem = await db.scalar(
                select(WorkspaceMember)
                .where(
                    WorkspaceMember.workspace_id == workspace_id,
                    WorkspaceMember.user_id == user_id,
                )
                .options(
                    selectinload(WorkspaceMember.user),
                    selectinload(WorkspaceMember.role),
                )
            )
            return mem
        except IntegrityError as e:
            await db.rollback()
            logger.warning("Integrity violation: %s", e.orig)
            raise HTTPException(status_code=409, detail="domain.conflict_error")
        except OperationalError:
            await db.rollback()
            logger.exception("DB operational error")
            raise HTTPException(status_code=503, detail="server.db_unavailable")
        except Exception:
            await db.rollback()
            logger.exception("Unexpected error")
            raise

    async def remove_workspace_member(
        self, db: AsyncSession, workspace_id: UUID, user_id: UUID, current_user: User
    ) -> None:
        ws = await self._check_workspace_owner(db, workspace_id, current_user.id)
        ensure_workspace_active(ws)
        self._check_target_member(ws, user_id, current_user)

        mem = await db.scalar(
            select(WorkspaceMember).where(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.user_id == user_id,
                WorkspaceMember.is_deleted.is_(False),
            )
        )
        if not mem:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="workspace.member_not_found",
            )

        now = datetime.now(UTC)
        mem.is_deleted = True
        mem.deleted_at = now
        # Projects the member owns in this workspace go to the workspace owner,
        # otherwise ownership would keep granting full access
        await db.execute(
            update(Project)
            .where(Project.workspace_id == workspace_id, Project.owner_id == user_id)
            .values(owner_id=ws.owner_id)
        )
        # Leaving the workspace also ends the memberships of its projects
        await db.execute(
            update(ProjectMember)
            .where(
                ProjectMember.user_id == user_id,
                ProjectMember.is_deleted.is_(False),
                ProjectMember.project_id.in_(
                    select(Project.id).where(Project.workspace_id == workspace_id)
                ),
            )
            .values(is_deleted=True, deleted_at=now)
        )
        from app.modules.projects.membership import unassign_open_tasks

        await unassign_open_tasks(
            db, user_id, select(Project.id).where(Project.workspace_id == workspace_id)
        )
        try:
            await db.commit()
        except IntegrityError as e:
            await db.rollback()
            logger.warning("Integrity violation: %s", e.orig)
            raise HTTPException(status_code=409, detail="domain.conflict_error")
        except OperationalError:
            await db.rollback()
            logger.exception("DB operational error")
            raise HTTPException(status_code=503, detail="server.db_unavailable")
        except Exception:
            await db.rollback()
            logger.exception("Unexpected error")
            raise

    async def cancel_workspace_invitation(
        self, db: AsyncSession, workspace_id: UUID, invite_id: UUID, current_user: User
    ) -> None:
        await self._check_workspace_owner(db, workspace_id, current_user.id)

        inv = await db.scalar(
            select(WorkspaceInvitation).where(
                WorkspaceInvitation.id == invite_id,
                WorkspaceInvitation.workspace_id == workspace_id,
                WorkspaceInvitation.is_deleted.is_(False),
            )
        )
        if not inv:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="workspace.invitation_not_found",
            )

        inv.is_deleted = True
        inv.deleted_at = datetime.now(UTC)
        inv.status = "cancelled"
        try:
            await db.commit()
        except IntegrityError as e:
            await db.rollback()
            logger.warning("Integrity violation: %s", e.orig)
            raise HTTPException(status_code=409, detail="domain.conflict_error")
        except OperationalError:
            await db.rollback()
            logger.exception("DB operational error")
            raise HTTPException(status_code=503, detail="server.db_unavailable")
        except Exception:
            await db.rollback()
            logger.exception("Unexpected error")
            raise


workspace_manager = WorkspaceManager()
