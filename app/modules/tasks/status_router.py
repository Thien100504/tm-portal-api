"""
Moving tasks: status (one task or several), board position and assignee.
"""

import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.events.task_events import task_events
from app.models.user import User
from app.modules.auth.dependencies import get_current_active_user
from app.modules.automation.manager import automation_manager
from app.modules.projects.dependencies import require_project_permission
from app.modules.rbac.manager import rbac_manager
from app.modules.tasks import schemas
from app.modules.tasks.manager import task_manager
from app.modules.tasks.status import change_task_status

router = APIRouter()


# ═════════════════════════════════════════════════════════════════════
# Status / Position / Assign
# ═════════════════════════════════════════════════════════════════════


async def _change_status(
    db: AsyncSession,
    background_tasks: BackgroundTasks,
    task,
    new_status: str,
    override: bool,
    current_user: User,
) -> None:
    """Every status change goes through app/modules/tasks/status.py (rules,
    events, notifications and unblocking, each exactly once)."""
    await change_task_status(
        db, background_tasks, task, new_status, override, current_user
    )


@router.post("/bulk/status", response_model=schemas.TaskBulkStatusResult)
async def bulk_update_task_status(
    body: schemas.TaskBulkStatusUpdate,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """
    Move several tasks to one status in one request (Kanban: drag a multi-selection).
    Each task follows the same rules as dragging it alone (PUT /{task_id}/position):
    task.update on its project, and only Project Managers move tasks past blockers.
    A task that cannot move is reported with its reason; the others still move.
    Done one after the other on one connection, instead of one request per task
    that together exhausted the database pool.
    """
    moved: list[uuid.UUID] = []
    failed: list[schemas.TaskBulkFailure] = []
    for task_id in dict.fromkeys(body.task_ids):  # drop duplicates, keep the order
        task = await task_manager.get_by_id(db, task_id)
        if not task:
            failed.append(schemas.TaskBulkFailure(id=task_id, detail="task.not_found"))
            continue
        if task.status == body.status:
            moved.append(task_id)
            continue
        try:
            await require_project_permission("task.update")(
                task.project_id, db, current_user
            )
            can_override = await rbac_manager.check_permission(
                db, current_user.id, "project.settings", project_id=task.project_id
            )
            await _change_status(
                db, background_tasks, task, body.status, can_override, current_user
            )
        except HTTPException as exc:
            # The permission check and the board rules refuse before changing anything,
            # so there is nothing to undo. No rollback: it would expire every loaded
            # object, current_user included, and the next task would fail to load it.
            failed.append(schemas.TaskBulkFailure(id=task_id, detail=str(exc.detail)))
            continue
        moved.append(task_id)
    return schemas.TaskBulkStatusResult(moved=moved, failed=failed)


@router.put("/{task_id}/status", response_model=schemas.TaskResponseBase)
async def update_task_status(
    task_id: uuid.UUID,
    status_in: schemas.TaskStatusUpdate,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    task = await task_manager.get_by_id(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="task.not_found")

    await require_project_permission("task.update")(task.project_id, db, current_user)
    # Forcing a status past blockers is a Project Manager decision
    if status_in.override and not await rbac_manager.check_permission(
        db, current_user.id, "project.settings", project_id=task.project_id
    ):
        raise HTTPException(status_code=403, detail="auth.only_pm_override")

    await _change_status(
        db, background_tasks, task, status_in.status, status_in.override, current_user
    )
    await db.refresh(task)
    return task


@router.put("/{task_id}/position", response_model=schemas.TaskResponseBase)
async def update_task_position(
    task_id: uuid.UUID,
    position_in: schemas.TaskPositionUpdate,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    task = await task_manager.get_by_id(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="task.not_found")
    await require_project_permission("task.update")(task.project_id, db, current_user)
    # Same rule as PUT /status: only Project Managers move tasks past blockers
    can_override = await rbac_manager.check_permission(
        db, current_user.id, "project.settings", project_id=task.project_id
    )

    # Dropping a card in another column is a status change like any other:
    # same rules, events, notifications and unblocking as PUT /status
    status_changed = task.status != position_in.status
    if status_changed:
        await _change_status(
            db, background_tasks, task, position_in.status, can_override, current_user
        )

    task = await task_manager.update_position(
        db,
        task,
        new_status=position_in.status,
        insert_after_id=position_in.insert_after_id,
        override=can_override,
    )
    await db.flush()
    await db.refresh(task)

    # the status change already told everyone; a reorder alone still needs a refresh
    if not status_changed:
        await task_events.emit(
            db,
            background_tasks,
            "task.updated",
            task,
            actor=current_user,
            extra={"changes": {"position": "Updated"}},
        )
    # the events (outbox) commit together with the change
    await db.commit()
    return task


@router.put("/{task_id}/assign", response_model=schemas.TaskResponseBase)
async def assign_task(
    task_id: uuid.UUID,
    assign_in: schemas.TaskAssign,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    task = await task_manager.get_by_id(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="task.not_found")
    await require_project_permission("task.update")(task.project_id, db, current_user)

    if assign_in.assignee_id:
        task = await task_manager.assign_task(db, task, assign_in.assignee_id)
        await automation_manager.execute_rules(
            db, task.project_id, "task.assigned", task
        )
    else:
        task.assignee_id = None

    await db.flush()
    await db.refresh(task)

    if task.assignee_id:
        await task_events.emit(
            db,
            background_tasks,
            "task.assigned",
            task,
            actor=current_user,
            extra={"assignee_id": str(task.assignee_id)},
        )

        if task.assignee_id != current_user.id:
            await task_events.emit_direct_notification(
                db,
                user_id=task.assignee_id,
                title_key="notification.task.assigned",
                title_params={"title": task.title[:60]},
                message_key="notification.task.assigned_by",
                message_params={"actor": current_user.full_name},
                type="assignment",
                entity_id=task.id,
                project_id=task.project_id,
            )
    else:
        await task_events.emit(
            db, background_tasks, "task.updated", task, actor=current_user
        )
    # the events (outbox) commit together with the change
    await db.commit()
    await db.refresh(task)
    return task
