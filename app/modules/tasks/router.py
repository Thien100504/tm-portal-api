"""
Task endpoints (/tasks): create, list, read, update and delete.

Status and assignment, comments, dependencies and the AI requests are in the
sibling *_router modules, included at the end of this file.
"""

import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.events.task_events import task_events
from app.models.user import User
from app.modules.auth.dependencies import get_current_active_user
from app.modules.automation.manager import automation_manager
from app.modules.projects.dependencies import (
    get_project_access,
    require_project_permission,
)
from app.modules.tasks import (
    ai_router,
    comments_router,
    dependency_router,
    schemas,
    status_router,
)
from app.modules.tasks.manager import task_manager

router = APIRouter(prefix="/tasks", tags=["tasks"])


# ═════════════════════════════════════════════════════════════════════
# CRUD
# ═════════════════════════════════════════════════════════════════════


@router.post(
    "", response_model=schemas.TaskResponseBase, status_code=status.HTTP_201_CREATED
)
async def create_task(
    task_in: schemas.TaskCreate,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    await require_project_permission("task.create")(
        task_in.project_id, db, current_user
    )

    task = await task_manager.create_task(
        db, obj_in=task_in, creator_id=current_user.id
    )
    await db.flush()
    await db.refresh(task)

    await automation_manager.execute_rules(db, task.project_id, "task.created", task)
    await db.flush()
    await db.refresh(task)

    extra = {}
    if task.assignee_id and task.assignee_id != current_user.id:
        assignee = await db.get(User, task.assignee_id)
        if assignee:
            extra["message"] = (
                f"Created by {current_user.full_name} · Assigned to {assignee.full_name}"
            )

    await task_events.emit(
        db, background_tasks, "task.created", task, actor=current_user, extra=extra
    )
    # the events (outbox) commit together with the change
    await db.commit()
    return task


@router.get("/my-day", response_model=list[schemas.TaskResponse])
async def get_my_day_tasks(
    workspace_id: uuid.UUID | None = Query(None, description="Filter by workspace"),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    from datetime import date

    from sqlalchemy import and_, func, select
    from sqlalchemy.orm import noload, selectinload

    from app.models.project import Project
    from app.models.task import Task

    today = date.today()
    stmt = select(Task).options(
        selectinload(Task.subtasks),
        noload(Task.dependencies),
        noload(Task.dependent_tasks),
    )
    if workspace_id:
        stmt = stmt.join(Project, Task.project_id == Project.id).where(
            Project.workspace_id == workspace_id
        )

    stmt = stmt.where(
        and_(
            Task.assignee_id == current_user.id,
            func.date(Task.deadline) == today,
            Task.is_deleted == False,
        )
    )
    stmt = stmt.order_by(Task.priority.desc(), Task.created_at.asc())
    result = await db.execute(stmt)
    tasks = list(result.scalars().all())
    for task in tasks:
        task.subtasks = [s for s in task.subtasks if not s.is_deleted]
    return tasks


@router.get("", response_model=list[schemas.TaskResponse])
async def get_tasks(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    await get_project_access(project_id, db, current_user)
    return await task_manager.get_tasks_by_project(db, project_id)


@router.get("/{task_id}", response_model=schemas.TaskResponse)
async def get_task(
    task_id: uuid.UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    task = await task_manager.get_by_id(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="task.not_found")
    await get_project_access(task.project_id, db, current_user)
    return task


@router.put("/{task_id}", response_model=schemas.TaskResponseBase)
async def update_task(
    task_id: uuid.UUID,
    task_in: schemas.TaskUpdate,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    task = await task_manager.get_by_id(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="task.not_found")
    await require_project_permission("task.update")(task.project_id, db, current_user)

    old_priority = task.priority
    task = await task_manager.update(db, db_obj=task, obj_in=task_in)

    if task_in.priority is not None and task_in.priority != old_priority:
        await automation_manager.execute_rules(
            db,
            task.project_id,
            "task.priority_changed",
            task,
            context={"old_priority": old_priority, "new_priority": task.priority},
        )

    await task_events.emit(
        db,
        background_tasks,
        "task.updated",
        task,
        actor=current_user,
        extra={"changes": task_in.model_dump(exclude_unset=True)},
    )
    # the events (outbox) commit together with the change
    await db.commit()
    await db.refresh(task)
    return task


@router.delete("/{task_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_task(
    task_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    task = await task_manager.get_by_id(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="task.not_found")
    if task.created_by == current_user.id:
        await get_project_access(task.project_id, db, current_user)
    else:
        await require_project_permission("task.delete")(
            task.project_id, db, current_user
        )

    await task_manager.soft_delete(db, task, current_user.id)
    await task_events.emit(
        db, background_tasks, "task.deleted", task, actor=current_user
    )
    # the events (outbox) commit together with the change
    await db.commit()


# The other task endpoints. They are added after the routes above, so the
# fixed paths here (/my-day) keep their precedence over /{task_id}.
router.include_router(status_router.router)
router.include_router(comments_router.router)
router.include_router(dependency_router.router)
router.include_router(ai_router.router)
