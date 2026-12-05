from __future__ import annotations

"""What system admins did (role and status changes, workspace and project
actions), kept for review on the admin page."""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, UUIDMixin


class AdminAuditLog(UUIDMixin, Base):
    __tablename__ = "admin_audit_logs"

    # the admin; kept as a snapshot too, so the entry still reads after the
    # account is deleted
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    actor_email: Mapped[str] = mapped_column(String, nullable=False)
    # e.g. user.role, user.status, workspace.archive, project.unarchive
    action: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    target_type: Mapped[str] = mapped_column(String(20), nullable=False)
    target_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    # name or email of the target at the time
    target_label: Mapped[str] = mapped_column(String, nullable=False, default="")
    details: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )
