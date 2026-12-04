"""The project's own details: name, description, start and end dates, the same
fields as the Edit project form (owner or project manager: project.settings)."""

import uuid
from datetime import date

from app.models.project import Project
from app.modules.projects.manager import project_manager
from app.modules.projects.schemas import ProjectUpdate

from .common import _failed, _ok, _toast, _write

DATE_FIELDS = ("start_date", "end_date")


def _date_arg(value) -> tuple[date | None, bool, str | None]:
    """start_date / end_date argument -> (date, clear, error); 'none' clears it."""
    text = str(value or "").strip()
    if text.lower() in ("none", "null", ""):
        return None, True, None
    try:
        return date.fromisoformat(text[:10]), False, None
    except ValueError:
        return None, False, "dates must look like 2026-12-10, or 'none' to clear one"


def _show(project: Project) -> str:
    return (
        f"name: {project.name}, start: {project.start_date or 'not set'}, "
        f"end: {project.end_date or 'not set'}"
    )


async def _update_project(db, args, project_id: uuid.UUID, **_):
    project = await db.get(Project, project_id)
    if not project:
        return _failed("project not found", reason_key="chatbot.reason.not_found")

    changes: dict = {}
    name = str(args.get("name") or "").strip()
    if name:
        changes["name"] = name
    if args.get("description") is not None:
        changes["description"] = str(args["description"]).strip() or None
    for field in DATE_FIELDS:
        if field not in args:
            continue
        day, clear, error = _date_arg(args[field])
        if error:
            return _failed(error, reason_key="chatbot.reason.invalid_input")
        changes[field] = None if clear else day

    # values the project already has are no change: never report an update
    # that did not happen
    changes = {k: v for k, v in changes.items() if getattr(project, k) != v}
    if not changes:
        return _ok(
            f"nothing changed: the project already has these values ({_show(project)}). "
            "Tell the user it was already so; do not say you updated it."
        )

    start = changes.get("start_date", project.start_date)
    end = changes.get("end_date", project.end_date)
    if start and end and end < start:
        return _failed(
            f"the end date ({end}) is before the start date ({start})",
            reason_key="chatbot.reason.invalid_input",
        )

    async with _write(db):
        await project_manager.update(
            db, db_obj=project, obj_in=ProjectUpdate(**changes)
        )
    toast = _toast("success", "chatbot.toast.project_updated", name=project.name)
    return _ok(f"updated the project ({_show(project)})", toast)
