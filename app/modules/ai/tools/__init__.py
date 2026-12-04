"""
Tools the project assistant can call. It acts for the user: every write needs
the permission the user would need in the app, and the workspace must use the
feature (a personal workspace has no sprints, epics, members or automation).

Every result starts with "OK:" or "FAILED: <reason>". The prompt tells the model
to report failures as failures; a failure also shows an error toast, so the
user sees the real outcome whatever the model writes.

dispatch_tool_call checks the permission and the feature, then runs the handler
(tasks, planning and automations submodules).
"""

import json
import logging
import uuid

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User

from .automations import _delete_automation, _list_automations, _toggle_automation
from .common import _failed, _invalid_reason, _refused, _toast  # noqa: F401
from .confirm import execute_pending  # noqa: F401
from .planning import (
    _complete_phase,
    _complete_sprint,
    _create_epic,
    _create_phase,
    _create_sprint,
    _list_epics,
    _list_phases,
    _list_sprints,
    _start_phase,
    _start_sprint,
    _update_epic,
)
from .project import _update_project
from .schema import (  # noqa: F401
    DATA_NOTICE,
    FEATURE_LABELS,
    MAX_DELETE_TASKS,
    PHASE_TOOLS,
    PRIORITIES,
    SPRINT_TOOLS,
    TOOL_FEATURES,
    TOOL_PERMISSIONS,
    TOOLS_SCHEMA,
    tools_for,
)
from .tasks import (
    _create_task,
    _delete_tasks,
    _list_members,
    _list_tasks,
    _restore_task,
    _update_task,
)

logger = logging.getLogger(__name__)


# ── dispatch ──────────────────────────────────────────────────────────────────


async def dispatch_tool_call(
    tool_call: dict,
    project_id: uuid.UUID,
    current_user: User,
    db: AsyncSession,
    lang: str = "vi",
    session_id: uuid.UUID | None = None,
    features: dict[str, bool] | None = None,
    methodology: str | None = None,
    archived: bool = False,
    tz: str | None = None,
) -> str:
    try:
        if hasattr(tool_call, "function"):
            name = tool_call.function.name
            args_str = tool_call.function.arguments
        else:
            name = tool_call.get("function", {}).get("name")
            args_str = tool_call.get("function", {}).get("arguments") or "{}"
        args = json.loads(args_str)
        if not isinstance(args, dict):
            raise ValueError
    except (TypeError, ValueError):
        return _failed("the tool arguments could not be read", toast=False)

    # Tools of a feature this workspace does not use (it may still be called
    # when a model writes the call as text)
    feature = TOOL_FEATURES.get(name)
    if features is not None and feature and not features.get(feature, True):
        label = FEATURE_LABELS.get(feature, feature)
        return _failed(
            f"{label} are turned off in this workspace (personal workspaces do not use them)",
            reason_key=f"chatbot.reason.feature_off.{feature}",
        )

    # Phases belong to Waterfall projects, sprints to the others
    if methodology is not None:
        if name in PHASE_TOOLS and methodology != "waterfall":
            return _failed(
                f"this project uses {methodology}, not Waterfall phases; a project manager can switch it in Edit project",
                reason_key="phase.error_not_waterfall",
            )
        if name in SPRINT_TOOLS and methodology == "waterfall":
            return _failed(
                "this is a Waterfall project: it is planned in phases, not sprints",
                reason_key="chatbot.reason.waterfall_no_sprints",
            )
        if name in SPRINT_TOOLS and methodology != "scrum":
            return _failed(
                "this is a Kanban project: work flows on the board without sprints; a project manager can switch it to Scrum in Edit project",
                reason_key="sprint.error_not_scrum",
            )

    # The assistant acts for the user: every write needs the same permission as
    # doing it by hand (chatting only requires read access to the project)
    required = TOOL_PERMISSIONS.get(name)
    if required:
        from app.modules.rbac.manager import rbac_manager

        # an archived project can only be viewed
        if archived:
            return _failed(
                "this project is archived: it can only be viewed; a project manager can restore it from the Projects page (Archived tab)",
                reason_key="project.archived",
            )

        allowed = await rbac_manager.check_permission(
            db, current_user.id, required, project_id=project_id
        )
        if not allowed:
            return _failed(
                f"the user does not have the '{required}' permission needed for this",
                reason_key="chatbot.reason.no_permission",
            )

    handler = _HANDLERS.get(name)
    if handler is None:
        return _failed(f"there is no tool '{name}'", toast=False)
    try:
        return await handler(
            db=db,
            args=args,
            project_id=project_id,
            user=current_user,
            session_id=session_id,
            features=features or {},
            methodology=methodology,
            tz=tz,
        )
    except HTTPException as exc:
        return _refused(exc)
    except (ValidationError, ValueError) as exc:
        return _failed(
            f"invalid input ({_invalid_reason(exc)})",
            reason_key="chatbot.reason.invalid_input",
        )
    except Exception:
        logger.exception("Assistant tool %s failed", name)
        return _failed("an unexpected error happened")


_HANDLERS = {
    "create_task": _create_task,
    "update_task": _update_task,
    "delete_tasks": _delete_tasks,
    "restore_task": _restore_task,
    "list_tasks": _list_tasks,
    "list_members": _list_members,
    "list_sprints": _list_sprints,
    "create_sprint": _create_sprint,
    "start_sprint": _start_sprint,
    "complete_sprint": _complete_sprint,
    "list_epics": _list_epics,
    "create_epic": _create_epic,
    "update_epic": _update_epic,
    "update_project": _update_project,
    "list_phases": _list_phases,
    "create_phase": _create_phase,
    "start_phase": _start_phase,
    "complete_phase": _complete_phase,
    "list_automations": _list_automations,
    "toggle_automation": _toggle_automation,
    "delete_automation": _delete_automation,
}
