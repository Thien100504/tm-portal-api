"""
Automation Schemas

Pydantic models for the automation rules endpoints.
"""

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

# ── Supported trigger events ──────────────────────────────────────────────────
VALID_TRIGGERS = {
    "task.created",
    "task.status_changed",
    "task.assigned",
    "task.priority_changed",
    "task.unblocked",
    "task.due_soon",
    "task.overdue",
    "task.stale",
}

# ── Supported action types ────────────────────────────────────────────────────
VALID_ACTIONS = {
    "set_status",
    "set_priority",
    "assign_to_sprint",
    "remove_from_sprint",
    "add_comment",
    "reassign",
    "ai_generate_subtasks",
    "ai_auto_estimate",
    "set_deadline",
    "send_custom_notification",
}


MAX_ACTIVE_RULES = 10
TASK_STATUSES = {"todo", "in_progress", "review", "done"}
TASK_PRIORITIES = {"low", "medium", "high"}
MAX_TEXT_VALUE = 2000
# who a send_custom_notification rule notifies; a rule saved without the
# list notifies the assignee, as rules always did
NOTIFY_RECIPIENTS = ("assignee", "creator", "managers")
DEFAULT_RECIPIENTS = ["assignee"]


def validate_action(actions: dict[str, Any]) -> None:
    """Reject an action whose value its handler could never use, when the rule
    is saved instead of silently doing nothing every time it fires."""
    from fastapi import HTTPException

    kind, value = actions.get("type"), actions.get("value")
    if kind not in VALID_ACTIONS:
        raise HTTPException(400, "automation.invalid_action")

    def bad():
        raise HTTPException(400, "automation.invalid_action_value")

    if kind == "set_status" and value not in TASK_STATUSES:
        bad()
    if kind == "set_priority" and value not in TASK_PRIORITIES:
        bad()
    if kind in ("assign_to_sprint", "reassign"):
        try:
            uuid.UUID(str(value))
        except (TypeError, ValueError):
            bad()
    if kind == "set_deadline":
        try:
            days = int(value)
        except (TypeError, ValueError):
            bad()
        if not 0 <= days <= 365:
            bad()
    if kind in ("add_comment", "send_custom_notification"):
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > MAX_TEXT_VALUE
        ):
            bad()
    if kind == "send_custom_notification" and "recipients" in actions:
        recipients = actions["recipients"]
        if (
            not isinstance(recipients, list)
            or not recipients
            or any(r not in NOTIFY_RECIPIENTS for r in recipients)
        ):
            bad()


class AutomationRuleCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    trigger_event: str = Field(
        ...,
        description="task.created | task.status_changed | task.assigned | task.priority_changed | task.unblocked | task.due_soon | task.overdue | task.stale",
    )
    conditions: dict[str, Any] | None = Field(
        None,
        description="Optional filters: to_status, from_status, priority, to_priority",
    )
    actions: dict[str, Any] = Field(
        ...,
        description='{"type": "set_status|set_priority|assign_to_sprint|remove_from_sprint|add_comment|reassign|ai_generate_subtasks|ai_auto_estimate|set_deadline|send_custom_notification", "value": "..."}; send_custom_notification also takes "recipients": ["assignee", "creator", "managers"] (default ["assignee"])',
    )
    is_active: bool = True


class AutomationRuleUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    conditions: dict[str, Any] | None = None
    actions: dict[str, Any] | None = None
    is_active: bool | None = None


class AutomationRuleResponse(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    name: str
    trigger_event: str
    conditions: dict[str, Any] | None
    actions: dict[str, Any]
    is_active: bool
    created_by: uuid.UUID | None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)
