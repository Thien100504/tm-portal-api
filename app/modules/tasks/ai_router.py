"""
AI requests on a task (breakdown into subtasks, estimate), handled by the AI
worker through RabbitMQ.
"""

import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.events.publisher import publish_reliably
from app.models.user import User
from app.modules.auth.dependencies import get_current_active_user
from app.modules.projects.dependencies import require_project_permission
from app.modules.tasks.manager import task_manager
from app.modules.workspaces.features import require_feature

router = APIRouter()


# ── Helper for AI events (simple RabbitMQ publish) ───────────────────
def _publish_rabbitmq(routing_key: str, payload: dict):
    publish_reliably(routing_key, payload)


# ═════════════════════════════════════════════════════════════════════
# AI
# ═════════════════════════════════════════════════════════════════════


@router.post(
    "/{task_id}/ai/breakdown",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_feature("enable_ai"))],
)
async def request_ai_breakdown(
    task_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    task = await task_manager.get_by_id(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="task.not_found")
    await require_project_permission("task.update")(task.project_id, db, current_user)

    background_tasks.add_task(
        _publish_rabbitmq,
        "task.ai.breakdown",
        {
            "task_id": str(task.id),
            "title": task.title,
            "description": task.description or "",
            "project_id": str(task.project_id),
            "actor_id": str(current_user.id),
        },
    )
    return {"status": "accepted", "message": "AI is breaking down the task"}


@router.post(
    "/{task_id}/ai/estimate",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_feature("enable_ai"))],
)
async def request_ai_estimate(
    task_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    task = await task_manager.get_by_id(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="task.not_found")
    await require_project_permission("task.update")(task.project_id, db, current_user)

    background_tasks.add_task(
        _publish_rabbitmq,
        "task.ai.estimate",
        {
            "task_id": str(task.id),
            "title": task.title,
            "description": task.description or "",
            "project_id": str(task.project_id),
            "actor_id": str(current_user.id),
        },
    )
    return {"status": "accepted", "message": "AI is estimating the task"}
