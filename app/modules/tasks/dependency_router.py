"""
Task dependencies, and moving the deadlines of the tasks that depend on one
(cascade deadline).
"""

import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.events.task_events import task_events
from app.models.user import User
from app.modules.auth.dependencies import get_current_active_user
from app.modules.projects.dependencies import (
    get_project_access,
    require_project_permission,
)
from app.modules.tasks import schemas
from app.modules.tasks.manager import task_manager

router = APIRouter()


# ═════════════════════════════════════════════════════════════════════
# Dependencies
# ═════════════════════════════════════════════════════════════════════


@router.post("/{task_id}/dependencies", response_model=schemas.TaskDependencyResponse)
async def add_dependency(
    task_id: uuid.UUID,
    dep_in: schemas.TaskDependencyCreate,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    task = await task_manager.get_by_id(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="task.not_found")
    await require_project_permission("task.update")(task.project_id, db, current_user)

    dep = await task_manager.add_dependency(
        db, task=task, depends_on_id=dep_in.depends_on_id
    )
    await db.flush()
    await task_events.emit(
        db, background_tasks, "task.updated", task, actor=current_user
    )
    # the events (outbox) commit together with the change
    await db.commit()
    await db.refresh(dep)
    return dep


@router.delete(
    "/{task_id}/dependencies/{depends_on_id}", status_code=status.HTTP_204_NO_CONTENT
)
async def remove_dependency(
    task_id: uuid.UUID,
    depends_on_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    task = await task_manager.get_by_id(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="task.not_found")
    await require_project_permission("task.update")(task.project_id, db, current_user)

    await task_manager.remove_dependency(db, task=task, depends_on_id=depends_on_id)
    await db.flush()
    await task_events.emit(
        db, background_tasks, "task.updated", task, actor=current_user
    )
    # the events (outbox) commit together with the change
    await db.commit()


# ═════════════════════════════════════════════════════════════════════
# Cascade Deadline
# ═════════════════════════════════════════════════════════════════════


@router.get(
    "/{task_id}/impacted-dependencies",
    response_model=list[schemas.ImpactedTaskResponse],
)
async def get_impacted_dependencies(
    task_id: uuid.UUID,
    delta_days: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    task = await task_manager.get_by_id(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="task.not_found")
    await get_project_access(task.project_id, db, current_user)

    descendants = await task_manager.get_impacted_descendants(db, task_id)
    from datetime import timedelta

    return [
        {
            "id": d.id,
            "title": d.title,
            "current_deadline": d.deadline,
            "new_deadline": (d.deadline + timedelta(days=delta_days))
            if d.deadline
            else None,
        }
        for d in descendants
    ]


@router.post("/{task_id}/cascade-deadline", status_code=status.HTTP_200_OK)
async def apply_cascade_deadline(
    task_id: uuid.UUID,
    request: schemas.CascadeDeadlineRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    task = await task_manager.get_by_id(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="task.not_found")
    await require_project_permission("task.update")(task.project_id, db, current_user)

    count = await task_manager.cascade_deadlines(db, task_id, request.delta_days)
    if count > 0:
        await task_events.emit(
            db, background_tasks, "task.updated", task, actor=current_user
        )
        # the event (outbox) commits together with the new deadlines
        await db.commit()

    return {"status": "ok", "updated_count": count}
