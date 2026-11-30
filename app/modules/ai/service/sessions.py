"""
Chat sessions and their messages (one list per user and project).
"""

from uuid import UUID

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ai import AIChatMessage, AIChatSession, chat_message_order


async def get_chat_sessions(db: AsyncSession, project_id: UUID, user_id: UUID):
    stmt = (
        select(AIChatSession)
        .where(AIChatSession.project_id == project_id, AIChatSession.user_id == user_id)
        .order_by(desc(AIChatSession.created_at))
    )
    result = await db.execute(stmt)
    return result.scalars().all()


async def create_chat_session(
    db: AsyncSession,
    project_id: UUID,
    user_id: UUID,
    title: str = "New Conversation",
    workspace_id: UUID | None = None,
):
    session = AIChatSession(
        project_id=project_id, user_id=user_id, title=title, workspace_id=workspace_id
    )
    db.add(session)
    await db.commit()
    await db.refresh(session)
    return session


async def get_chat_messages(
    db: AsyncSession, session_id: UUID, user_id: UUID, project_id: UUID
):
    stmt = (
        select(AIChatMessage)
        .join(AIChatSession)
        .where(
            AIChatMessage.session_id == session_id,
            AIChatSession.user_id == user_id,
            # a session only belongs to the project it was created in
            AIChatSession.project_id == project_id,
        )
        .order_by(*chat_message_order())
    )
    result = await db.execute(stmt)
    return result.scalars().all()
