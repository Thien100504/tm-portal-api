"""
Planning tools: sprints (Scrum), epics, and phases (Waterfall).
"""

from app.models.project import Project
from app.modules.epics.manager import epic_manager
from app.modules.epics.schemas import EpicCreate, EpicUpdate
from app.modules.phases.manager import phase_manager
from app.modules.phases.schemas import PhaseCreate
from app.modules.sprints.manager import sprint_manager
from app.modules.sprints.schemas import SprintCreate

from fastapi import HTTPException
from sqlalchemy import func, select

from app.models.task import Task

from .common import _date, _failed, _ok, _refused, _toast, _uuid, _write
from .confirm import _ask_confirmation
from .schema import DATA_NOTICE

# ── sprints ───────────────────────────────────────────────────────────────────


async def _list_sprints(db, project_id, **_):
    sprints = await sprint_manager.get_sprints_by_project(db, project_id)
    if not sprints:
        return "OK: no sprints yet."
    lines = [f"- {s.name} (status: {s.status}) | ID: `{s.id}`" for s in sprints]
    return "OK: " + DATA_NOTICE + "\n".join(lines)


async def _create_sprint(db, args, project_id, **_):
    sprint_in = SprintCreate(
        name=str(args.get("name") or "").strip(),
        goal=args.get("goal") or None,
        start_date=_date(args.get("start_date")),
        end_date=_date(args.get("end_date")),
    )
    async with _write(db):
        sprint = await sprint_manager.create(
            db, obj_in=sprint_in, project_id=project_id
        )
    toast = _toast("success", "chatbot.toast.sprint_created", name=sprint.name)
    return _ok(
        f"created sprint '{sprint.name}' (planning; start it with start_sprint)", toast
    )


async def _sprint_of(db, value, project_id):
    sprint = await sprint_manager.get(db, _uuid(value)) if _uuid(value) else None
    if (
        not sprint
        or sprint.project_id != project_id
        or getattr(sprint, "is_deleted", False)
    ):
        return None
    return sprint


async def _start_sprint(db, args, project_id, **_):
    sprint = await _sprint_of(db, args.get("sprint_id"), project_id)
    if not sprint:
        return _failed(
            "sprint not found (call list_sprints)",
            reason_key="chatbot.reason.not_found",
        )
    async with _write(db):
        await sprint_manager.start_sprint(db, sprint)
    toast = _toast("success", "chatbot.toast.sprint_started", name=sprint.name)
    return _ok(f"started sprint '{sprint.name}'", toast)


async def _complete_sprint(db, args, project_id, user, session_id, **_):
    """Completing a sprint moves its unfinished tasks and is hard to undo, so it
    waits for the user's click on a confirmation card, like a delete."""
    sprint = await _sprint_of(db, args.get("sprint_id"), project_id)
    if not sprint:
        return _failed(
            "sprint not found (call list_sprints)",
            reason_key="chatbot.reason.not_found",
        )
    if sprint.status != "active":  # checked now, not after the user's click
        return _refused(HTTPException(400, detail="sprint.error_not_active"))
    target = _uuid(args.get("target_sprint_id"))
    return await _ask_confirmation(
        {
            "kind": "complete_sprint",
            "project_id": str(project_id),
            "ids": [str(sprint.id)],
            "titles": [sprint.name],
            "target_sprint_id": str(target) if target else None,
        },
        user,
        session_id,
    )


# ── epics ─────────────────────────────────────────────────────────────────────


async def _list_epics(db, project_id, **_):
    project = await db.get(Project, project_id)
    epics = await epic_manager.get_epics_by_project(db, project_id)
    if project:
        shared = await epic_manager.get_epics_by_workspace(db, project.workspace_id)
        epics += [e for e in shared if e.project_id is None]
    if not epics:
        return "OK: no epics yet."
    lines = [
        f"- {e.name} (status: {e.status}, due: {e.due_date or 'none'}"
        f"{', whole workspace' if e.project_id is None else ''}) | ID: `{e.id}`"
        for e in epics
    ]
    return "OK: " + DATA_NOTICE + "\n".join(lines)


async def _create_epic(db, args, project_id, **_):
    epic_in = EpicCreate(
        name=str(args.get("name") or "").strip(),
        description=args.get("description") or None,
        due_date=_date(args.get("due_date")),
        project_id=project_id,
    )
    project = await db.get(Project, project_id)
    epic_in.workspace_id = project.workspace_id if project else None
    async with _write(db):
        epic = await epic_manager.create(db, obj_in=epic_in)
    toast = _toast("success", "chatbot.toast.epic_created", name=epic.name)
    return _ok(f"created epic '{epic.name}'", toast)


async def _update_epic(db, args, project_id, **_):
    epic = (
        await epic_manager.get(db, _uuid(args.get("epic_id")))
        if _uuid(args.get("epic_id"))
        else None
    )
    if not epic or epic.is_deleted:
        return _failed(
            "epic not found (call list_epics)", reason_key="chatbot.reason.not_found"
        )
    if epic.project_id != project_id:
        return _failed(
            "this epic is shared by the whole workspace; only workspace admins change it, in the Roadmap",
            reason_key="chatbot.reason.no_permission",
        )
    changes = {k: args[k] for k in ("name", "description", "status") if args.get(k)}
    if args.get("due_date"):
        changes["due_date"] = _date(args["due_date"])
    if not changes:
        return _failed("nothing to change was given", toast=False)
    async with _write(db):
        await epic_manager.update(db, db_obj=epic, obj_in=EpicUpdate(**changes))
    toast = _toast("success", "chatbot.toast.epic_updated", name=epic.name)
    return _ok(f"updated epic '{epic.name}'", toast)


# ── phases (Waterfall) ───────────────────────────────────────────────────────


async def _list_phases(db, project_id, **_):
    phases = await phase_manager.list_phases(db, project_id)
    if not phases:
        return "OK: no phases yet (a project manager can add them, or use the standard phases on the Waterfall page)."
    lines = [
        f"- {p['position'] + 1}. {p['name']} (status: {p['status']}, tasks done: "
        f"{p['done_count']}/{p['task_count']}, {p['start_date'] or '?'} -> {p['end_date'] or '?'})"
        f" | ID: `{p['id']}`"
        for p in phases
    ]
    return "OK: " + DATA_NOTICE + "\n".join(lines)


async def _phase_of(db, value, project_id):
    from app.models.phase import ProjectPhase

    phase_uuid = _uuid(value)
    phase = await db.get(ProjectPhase, phase_uuid) if phase_uuid else None
    return phase if phase and phase.project_id == project_id else None


async def _create_phase(db, args, project_id, **_):
    phase_in = PhaseCreate(
        name=str(args.get("name") or "").strip(),
        description=args.get("description") or None,
        start_date=_date(args.get("start_date")),
        end_date=_date(args.get("end_date")),
    )
    async with _write(db):
        phase = await phase_manager.create(db, project_id, phase_in)
    toast = _toast("success", "chatbot.toast.phase_created", name=phase.name)
    return _ok(
        f"created phase '{phase.name}' (number {phase.position + 1}, planned)", toast
    )


async def _start_phase(db, args, project_id, **_):
    phase = await _phase_of(db, args.get("phase_id"), project_id)
    if not phase:
        return _failed(
            "phase not found (call list_phases)", reason_key="chatbot.reason.not_found"
        )
    async with _write(db):
        await phase_manager.start(db, phase, bool(args.get("override")))
    toast = _toast("success", "chatbot.toast.phase_started", name=phase.name)
    return _ok(f"started phase '{phase.name}'", toast)


async def _complete_phase(db, args, project_id, user, session_id, **_):
    """Completing a phase waits for the user's click on a confirmation card. The
    checks the app would make run now, so the model hears about open tasks
    before any card is shown."""
    phase = await _phase_of(db, args.get("phase_id"), project_id)
    if not phase:
        return _failed(
            "phase not found (call list_phases)", reason_key="chatbot.reason.not_found"
        )
    override = bool(args.get("override"))
    if phase.status != "in_progress":
        return _refused(HTTPException(400, detail="phase.error_not_in_progress"))
    if not override:
        open_tasks = await db.scalar(
            select(func.count(Task.id)).where(
                Task.phase_id == phase.id,
                Task.is_deleted.is_(False),
                Task.status != "done",
            )
        )
        if open_tasks:
            return _refused(HTTPException(400, detail="phase.error_tasks_not_done"))
    return await _ask_confirmation(
        {
            "kind": "complete_phase",
            "project_id": str(project_id),
            "ids": [str(phase.id)],
            "titles": [phase.name],
            "override": override,
        },
        user,
        session_id,
    )
