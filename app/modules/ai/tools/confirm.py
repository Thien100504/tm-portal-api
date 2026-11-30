"""
Destructive or hard-to-undo tools do not act at once: they save a pending
action and show a confirmation card; execute_pending runs it when the user
confirms. Kinds: delete_tasks, delete_rule, complete_sprint, complete_phase.
"""

import json
import logging
import uuid
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.project import Project
from app.models.task import Task
from app.models.user import User
from app.modules.ai import pending_actions
from app.modules.automation.manager import automation_manager
from app.modules.phases.manager import phase_manager
from app.modules.sprints.manager import sprint_manager
from app.modules.tasks.manager import task_manager

from .common import _failed
from .schema import MAX_DELETE_TASKS

logger = logging.getLogger(__name__)

# The permission each kind needs, checked again when the user confirms
REQUIRED = {
    "delete_tasks": "task.delete",
    "delete_rule": "project.settings",
    "complete_sprint": "sprint.manage",
    "complete_phase": "project.settings",
}
# What the model is told: what the card asks, its button, and the word for done
ASKING = {
    "delete_tasks": ("deleting {n} task(s)", "Delete", "deleted"),
    "delete_rule": ("deleting the rule", "Delete", "deleted"),
    "complete_sprint": ("completing the sprint", "Complete", "completed"),
    "complete_phase": ("completing the phase", "Complete", "completed"),
}


def _confirm_card(token: str, action: dict) -> str:
    """Marker the chat UI turns into a confirmation card (confirm / cancel)."""
    payload = {"token": token, "kind": action["kind"], "titles": action["titles"]}
    return f"[confirm]{json.dumps(payload, ensure_ascii=False)}[/confirm]"


async def _ask_confirmation(
    action: dict, user: User, session_id: uuid.UUID | None
) -> str:
    """Store an action for the user to confirm; the model can never carry it out."""
    what, button, done = ASKING[action["kind"]]
    what = what.format(n=len(action["titles"]))
    if session_id is None:
        return _failed(f"{what} from the chat needs a chat session", toast=False)
    action = {**action, "user_id": str(user.id), "session_id": str(session_id)}
    try:
        token = await pending_actions.save(action)
    except Exception:
        logger.exception("Could not store a pending assistant action")
        return _failed("this is unavailable right now; the user can do it in the app")
    return (
        f"{_confirm_card(token, action)}\n"
        f"OK: asked the user to confirm {what}. Nothing happens until they press "
        f"{button} on the card; do not say it was {done}."
    )


async def execute_pending(db: AsyncSession, action: dict, user: User) -> dict:
    """
    Carry out an action the user confirmed by clicking. Permission is checked
    again (it may have changed since the card was shown). Raises HTTPException,
    also when the action is no longer possible (sprint already completed...).
    """
    from app.modules.rbac.manager import rbac_manager

    project_id = uuid.UUID(action["project_id"])
    kind = action["kind"]
    required = REQUIRED[kind]
    project = await db.get(Project, project_id)
    if project is not None and getattr(project, "status", None) == "archived":
        raise HTTPException(status_code=409, detail="project.archived")
    if not await rbac_manager.check_permission(
        db, user.id, required, project_id=project_id
    ):
        raise HTTPException(
            status_code=403, detail=f"project.missing_permission_{required}"
        )

    if kind == "delete_tasks":
        now = datetime.now(UTC)
        deleted = 0
        for tid in action["ids"][:MAX_DELETE_TASKS]:
            task_uuid = uuid.UUID(tid)
            task = await task_manager.get_by_id(db, task_uuid)
            if not task or task.project_id != project_id or task.is_deleted:
                continue
            task.is_deleted = True
            task.deleted_at = now
            task.deleted_by = user.id
            await db.execute(
                sa_update(Task)
                .where(Task.parent_task_id == task_uuid, Task.is_deleted.is_(False))
                .values(is_deleted=True, deleted_at=now, deleted_by=user.id)
            )
            deleted += 1
        await db.commit()
        return {"kind": kind, "count": deleted}

    if kind == "complete_sprint":
        sprint = await sprint_manager.get(db, uuid.UUID(action["ids"][0]))
        if not sprint or sprint.project_id != project_id:
            raise HTTPException(status_code=404, detail="sprint.not_found")
        target = action.get("target_sprint_id")
        await sprint_manager.complete_sprint(
            db,
            sprint,
            "next_sprint" if target else "backlog",
            uuid.UUID(target) if target else None,
        )
        await db.commit()
        return {"kind": kind, "count": 1, "name": sprint.name}

    if kind == "complete_phase":
        from app.models.phase import ProjectPhase

        phase = await db.get(ProjectPhase, uuid.UUID(action["ids"][0]))
        if not phase or phase.project_id != project_id:
            raise HTTPException(status_code=404, detail="phase.not_found")
        await phase_manager.complete(db, phase, bool(action.get("override")))
        await db.commit()
        return {"kind": kind, "count": 1, "name": phase.name}

    rule = await automation_manager.get(db, uuid.UUID(action["ids"][0]))
    if not rule or rule.project_id != project_id:
        raise HTTPException(status_code=404, detail="automation.not_found")
    name = rule.name
    await automation_manager.delete(db, rule)
    await db.commit()
    return {"kind": kind, "count": 1, "name": name}
