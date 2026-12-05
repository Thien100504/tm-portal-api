"""Admin audit log: every change a system admin makes is written in the same
transaction as the change, so a change is never kept without its entry."""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AdminAuditLog
from app.models.user import User

ACTIONS = (
    "user.role",
    "user.status",
    "user.profile",
    "user.password_reset",
    "workspace.archive",
    "workspace.unarchive",
    "workspace.transfer",
    "workspace.delete",
    "project.archive",
    "project.unarchive",
)


def record(
    db: AsyncSession,
    actor: User,
    action: str,
    target_type: str,
    target_id: UUID | None,
    target_label: str,
    **details,
) -> None:
    """Add an entry; the caller's commit saves it with the change."""
    db.add(
        AdminAuditLog(
            actor_id=actor.id,
            actor_email=actor.email,
            action=action,
            target_type=target_type,
            target_id=target_id,
            target_label=target_label or "",
            details={k: v for k, v in details.items() if v is not None},
        )
    )


async def list_entries(
    db: AsyncSession, action: str | None, limit: int, offset: int
) -> tuple[list[AdminAuditLog], int]:
    query = select(AdminAuditLog)
    count = select(func.count(AdminAuditLog.id))
    if action:
        query = query.where(AdminAuditLog.action == action)
        count = count.where(AdminAuditLog.action == action)
    rows = await db.scalars(
        query.order_by(AdminAuditLog.created_at.desc()).limit(limit).offset(offset)
    )
    return list(rows.all()), await db.scalar(count) or 0
