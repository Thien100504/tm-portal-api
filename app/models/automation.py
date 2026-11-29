from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import Boolean, DateTime, ForeignKey, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

if TYPE_CHECKING:
    from .project import Project
    from .user import User

from .base import Base, UUIDMixin


class AutomationRule(UUIDMixin, Base):
    __tablename__ = "automation_rules"

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String, nullable=False)
    trigger_event: Mapped[str] = mapped_column(String, nullable=False)
    conditions: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    actions: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    # Relationships
    project: Mapped[Project] = relationship(
        "Project", back_populates="automation_rules"
    )
    creator: Mapped[User | None] = relationship(
        "User", back_populates="automation_rules", foreign_keys=[created_by]
    )


class AutomationTimeTrigger(UUIDMixin, Base):
    """
    A time-based trigger (task.due_soon, task.overdue, task.stale) that already
    fired for a task. `mark` is what the trigger depends on: the deadline for
    due soon / overdue, the last update for stale. A new deadline, or a task
    that was touched and then left alone again, fires it once more.
    """

    __tablename__ = "automation_time_triggers"
    __table_args__ = (
        UniqueConstraint(
            "task_id",
            "trigger_event",
            "mark",
            name="uq_automation_time_triggers_task_trigger_mark",
        ),
    )

    task_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    trigger_event: Mapped[str] = mapped_column(String(50), nullable=False)
    mark: Mapped[str] = mapped_column(String(64), nullable=False)
    fired_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
