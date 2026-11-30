"""
The one way a task changes status.

PUT /tasks/{id}/status, dragging a card (PUT /tasks/{id}/position), the bulk
move and the AI assistant all call change_task_status, so every path runs the
same board rules, automation rules, events and notifications, exactly once.
Automation rules run here, in the request; the automation worker no longer
runs them again for the published events (that ran every rule twice).
"""

from typing import Any

from fastapi import BackgroundTasks
from sqlalchemy.ext.asyncio import AsyncSession

from app.events.task_events import task_events
from app.models.task import Comment, Task
from app.modules.automation.manager import automation_manager
from app.modules.tasks.manager import task_manager

UNBLOCKED_COMMENT = (
    "✅ All blocking tasks are done. You can start working on this task."
)


async def change_task_status(
    db: AsyncSession,
    background_tasks: BackgroundTasks,
    task: Task,
    new_status: str,
    override: bool,
    actor: Any,
) -> Task:
    """
    Move one task to new_status. The caller has already checked the user's
    permission (and whether they may override blockers). Raises HTTPException
    when the board rules refuse, before anything changed.
    """
    old_status = task.status
    task = await task_manager.update_status(db, task, new_status, override=override)
    await db.flush()
    await db.refresh(task)

    await automation_manager.execute_rules(
        db,
        task.project_id,
        "task.status_changed",
        task,
        context={"old_status": old_status, "new_status": task.status},
    )

    await task_events.emit(
        db,
        background_tasks,
        "task.updated",
        task,
        actor=actor,
        extra={
            "changes": {"status": task.status, "old_status": old_status},
            "title": f"🔄 {task.title[:60]}",
            "message": f"Moved {old_status} → {task.status} by {actor.full_name}",
        },
    )

    if task.status == "done" and old_status != "done":
        await _on_completed(db, background_tasks, task, actor)
    # one transaction: the move, what it unblocked, and every event (outbox)
    await db.commit()
    return task


async def _on_completed(
    db: AsyncSession, background_tasks: BackgroundTasks, task: Task, actor: Any
) -> None:
    await task_events.emit(db, background_tasks, "task.completed", task, actor=actor)

    if task.created_by and task.created_by != actor.id:
        await task_events.emit_direct_notification(
            db,
            user_id=task.created_by,
            title_key="notification.task.completed",
            title_params={"title": task.title[:60]},
            message_key="notification.task.completed_by",
            message_params={"actor": actor.full_name},
            type="success",
            entity_id=task.id,
            project_id=task.project_id,
        )

    # Tasks that were only waiting for this one. auto_start ones start right
    # away (with the status rules); the others get a note on the task.
    unblocked = await task_manager.check_and_unblock_dependents(db, task.id)
    started: list[Task] = []
    for waiting in unblocked:
        if waiting.auto_start and waiting.status == "todo":
            await task_manager.update_status(db, waiting, "in_progress")
            await automation_manager.execute_rules(
                db,
                waiting.project_id,
                "task.status_changed",
                waiting,
                context={"old_status": "todo", "new_status": "in_progress"},
            )
            started.append(waiting)
        else:
            author = waiting.assignee_id or waiting.created_by
            if author:
                db.add(
                    Comment(
                        task_id=waiting.id, user_id=author, content=UNBLOCKED_COMMENT
                    )
                )
        await automation_manager.execute_rules(
            db, waiting.project_id, "task.unblocked", waiting
        )
    await db.flush()

    for waiting in unblocked:
        if waiting.assignee_id:
            await task_events.emit_direct_notification(
                db,
                user_id=waiting.assignee_id,
                title_key="notification.task.unblocked",
                title_params={"title": waiting.title[:60]},
                message_key="notification.task.unblocked_message",
                message_params={},
                type="info",
                entity_id=waiting.id,
                project_id=waiting.project_id,
            )
        if waiting in started:
            await task_events.emit(
                db,
                background_tasks,
                "task.updated",
                waiting,
                actor=actor,
                extra={"changes": {"status": "in_progress", "old_status": "todo"}},
            )
        await task_events.emit(
            db, background_tasks, "task.unblocked", waiting, actor=actor
        )
