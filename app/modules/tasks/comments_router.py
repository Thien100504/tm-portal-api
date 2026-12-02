"""
Task comments.
"""

import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.events.task_events import task_events
from app.models.user import User
from app.modules.auth.dependencies import get_current_active_user
from app.modules.projects.dependencies import ensure_not_archived, get_project_access
from app.modules.tasks import schemas
from app.modules.tasks.manager import task_manager

router = APIRouter()


# ═════════════════════════════════════════════════════════════════════
# Comments
# ═════════════════════════════════════════════════════════════════════


@router.post("/{task_id}/comments", response_model=schemas.CommentResponse)
async def add_comment(
    task_id: uuid.UUID,
    comment_in: schemas.CommentCreate,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    task = await task_manager.get_by_id(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="task.not_found")
    project = await get_project_access(task.project_id, db, current_user)
    ensure_not_archived(project)  # an archived project is read-only

    comment = await task_manager.add_comment(
        db, task_id=task_id, user_id=current_user.id, content=comment_in.content
    )
    await db.flush()
    await db.refresh(comment)

    await task_events.emit(
        db,
        background_tasks,
        "task.commented",
        task,
        actor=current_user,
        extra={
            "comment_id": str(comment.id),
            "content": comment.content,
            "message": f"{task.title[:60]}: {comment.content[:100]}",
        },
    )
    # the events (outbox) commit together with the change
    await db.commit()
    return comment


@router.get("/{task_id}/comments", response_model=list[schemas.CommentResponse])
async def get_comments(
    task_id: uuid.UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    task = await task_manager.get_by_id(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="task.not_found")
    await get_project_access(task.project_id, db, current_user)
    return await task_manager.get_comments(db, task_id=task_id)
