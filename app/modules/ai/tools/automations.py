"""
Automation rule tools: list, turn on or off, delete (with confirmation).
"""

from app.modules.automation.manager import automation_manager

from .common import _failed, _ok, _toast, _uuid, _write
from .confirm import _ask_confirmation
from .schema import DATA_NOTICE

# ── automation rules ─────────────────────────────────────────────────────────


async def _list_automations(db, project_id, **_):
    rules = await automation_manager.list_by_project(db, project_id)
    if not rules:
        return "OK: no automation rules."
    lines = [f"- {r.name} (active: {r.is_active}) | ID: `{r.id}`" for r in rules]
    return "OK: " + DATA_NOTICE + "\n".join(lines)


async def _toggle_automation(db, args, project_id, **_):
    rule = (
        await automation_manager.get(db, _uuid(args.get("rule_id")))
        if _uuid(args.get("rule_id"))
        else None
    )
    if not rule or rule.project_id != project_id:
        return _failed(
            "rule not found (call list_automations)",
            reason_key="chatbot.reason.not_found",
        )
    async with _write(db):
        await automation_manager.toggle(db, rule)
    key = "rule_enabled" if rule.is_active else "rule_disabled"
    toast = _toast("success", f"chatbot.toast.{key}", name=rule.name)
    return _ok(
        f"{'enabled' if rule.is_active else 'disabled'} rule '{rule.name}'", toast
    )


async def _delete_automation(db, args, project_id, user, session_id, **_):
    rule = (
        await automation_manager.get(db, _uuid(args.get("rule_id")))
        if _uuid(args.get("rule_id"))
        else None
    )
    if not rule or rule.project_id != project_id:
        return _failed(
            "rule not found (call list_automations)",
            reason_key="chatbot.reason.not_found",
        )
    return await _ask_confirmation(
        {
            "kind": "delete_rule",
            "project_id": str(project_id),
            "ids": [str(rule.id)],
            "titles": [rule.name],
        },
        user,
        session_id,
    )
