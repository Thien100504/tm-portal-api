import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.base_manager import BaseManager
from app.models.user import User
from app.modules.auth.schemas import UserCreate, UserUpdate
from app.modules.auth.security import get_password_hash


def escape_like(value: str) -> str:
    """Escape LIKE/ILIKE wildcards so user input is matched literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class UserManager(BaseManager[User, UserCreate, UserUpdate]):
    async def get_by_email(self, db: AsyncSession, email: str) -> User | None:
        """Get a User by email"""
        stmt = select(self.model).where(self.model.email == email)
        result = await db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_email_ci(self, db: AsyncSession, email: str) -> User | None:
        """Get a User by email, ignoring case (Google may differ in case from sign-up)"""
        stmt = select(self.model).where(func.lower(self.model.email) == email.lower())
        result = await db.execute(stmt)
        return result.scalars().first()

    async def get_by_google_sub(self, db: AsyncSession, sub: str) -> User | None:
        stmt = select(self.model).where(self.model.google_sub == sub)
        result = await db.execute(stmt)
        return result.scalar_one_or_none()

    async def create(self, db: AsyncSession, *, obj_in: UserCreate, **kwargs) -> User:
        """Override create to hash the password before saving"""
        return await self._create_with_workspace(
            db,
            User(
                email=obj_in.email,
                password_hash=get_password_hash(obj_in.password),
                full_name=obj_in.full_name,
            ),
        )

    async def create_from_google(
        self,
        db: AsyncSession,
        *,
        email: str,
        full_name: str,
        google_sub: str,
        avatar_url: str | None,
    ) -> User:
        """A new account from Google sign-in: no password until the user sets one"""
        return await self._create_with_workspace(
            db,
            User(
                email=email,
                password_hash=None,
                full_name=full_name,
                google_sub=google_sub,
                avatar_url=avatar_url,
            ),
        )

    async def _create_with_workspace(self, db: AsyncSession, db_user: User) -> User:
        db.add(db_user)
        await db.commit()
        await db.refresh(db_user)

        # Create a default workspace (Personal Workspace) for the new user
        from app.models.workspace import Workspace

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
        default_ws = Workspace(
            name="Personal Workspace",
            type="personal",
            owner_id=db_user.id,
            settings=default_settings,
        )
        db.add(default_ws)
        await db.commit()

        return db_user

    async def search_users(
        self,
        db: AsyncSession,
        query: str,
        viewer_id: uuid.UUID,
        workspace_id: uuid.UUID | None = None,
    ) -> list[User]:
        """Active users matching the email or name who share a team workspace
        with the viewer (as its owner or an active member), or only the given
        workspace when it is one of those."""
        from app.models.workspace import Workspace, WorkspaceMember

        mine = (
            select(Workspace.id)
            .where(Workspace.type == "team")
            .where(
                (Workspace.owner_id == viewer_id)
                | Workspace.id.in_(
                    select(WorkspaceMember.workspace_id).where(
                        WorkspaceMember.user_id == viewer_id,
                        WorkspaceMember.is_deleted.is_(False),
                    )
                )
            )
        )
        if workspace_id is not None:
            mine = mine.where(Workspace.id == workspace_id)
        teammates = select(WorkspaceMember.user_id).where(
            WorkspaceMember.workspace_id.in_(mine),
            WorkspaceMember.is_deleted.is_(False),
        )
        owners = select(Workspace.owner_id).where(Workspace.id.in_(mine))
        like = f"%{escape_like(query)}%"
        stmt = (
            select(self.model)
            .where(
                self.model.is_active.is_(True),
                self.model.id.in_(teammates) | self.model.id.in_(owners),
                self.model.email.ilike(like, escape="\\")
                | self.model.full_name.ilike(like, escape="\\"),
            )
            .order_by(self.model.full_name)
            .limit(20)
        )
        result = await db.execute(stmt)
        return list(result.scalars().all())

    async def update(
        self, db: AsyncSession, *, db_obj: User, obj_in: UserUpdate | dict
    ) -> User:
        """Override update to hash the password if it changed"""
        if isinstance(obj_in, dict):
            update_data = obj_in
        else:
            update_data = obj_in.model_dump(exclude_unset=True)

        update_data.pop("current_password", None)
        if "password" in update_data:
            hashed_password = get_password_hash(update_data["password"])
            del update_data["password"]
            update_data["password_hash"] = hashed_password
            # like a reset: every session signed in with the old password ends
            update_data["password_changed_at"] = datetime.now(UTC)

        return await super().update(db, db_obj=db_obj, obj_in=update_data)


user_manager = UserManager(User)
