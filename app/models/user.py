from __future__ import annotations

from typing import TYPE_CHECKING

from datetime import datetime

from sqlalchemy import Boolean, DateTime, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base, TimestampMixin, UUIDMixin

if TYPE_CHECKING:
    from .automation import AutomationRule
    from .project import Project, ProjectMember
    from .task import Comment, Task


class User(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "users"

    email: Mapped[str] = mapped_column(String, unique=True, index=True, nullable=False)
    # None for an account created through Google sign-in until it sets a password
    password_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    # Google's stable account id (the ID token's "sub"); set once the account
    # signs in with Google
    # tokens issued before this moment are no longer accepted (password reset)
    password_changed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    google_sub: Mapped[str | None] = mapped_column(
        String, unique=True, index=True, nullable=True
    )
    full_name: Mapped[str] = mapped_column(String, nullable=False)
    system_role: Mapped[str] = mapped_column(String, default="user", nullable=False)
    avatar_url: Mapped[str | None] = mapped_column(String, nullable=True)
    telegram_chat_id: Mapped[str | None] = mapped_column(String, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # last sign-in or token refresh: "active in the last 7 days" on the admin page
    last_login_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    @property
    def has_password(self) -> bool:
        return bool(self.password_hash)

    @property
    def google_linked(self) -> bool:
        return bool(self.google_sub)

    # Relationships
    owned_projects: Mapped[list[Project]] = relationship(
        "Project", back_populates="owner", foreign_keys="[Project.owner_id]"
    )
    project_memberships: Mapped[list[ProjectMember]] = relationship(
        "ProjectMember", back_populates="user", foreign_keys="[ProjectMember.user_id]"
    )
    assigned_tasks: Mapped[list[Task]] = relationship(
        "Task", back_populates="assignee", foreign_keys="[Task.assignee_id]"
    )
    created_tasks: Mapped[list[Task]] = relationship(
        "Task", back_populates="creator", foreign_keys="[Task.created_by]"
    )
    comments: Mapped[list[Comment]] = relationship(
        "Comment", back_populates="user", foreign_keys="[Comment.user_id]"
    )
    automation_rules: Mapped[list[AutomationRule]] = relationship(
        "AutomationRule", back_populates="creator"
    )
