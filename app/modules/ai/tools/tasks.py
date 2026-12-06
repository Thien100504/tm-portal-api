"""
Task tools: create, update, delete (with confirmation), restore and list tasks;
list the project members.
"""

from fastapi import BackgroundTasks
from sqlalchemy import desc, func, select
from sqlalchemy import update as sa_update

from app.core.text_search import contains_text
from app.events.task_events import task_events
from app.models.epic import Epic
from app.models.project import Project
from app.models.task import Task
from app.models.user import User
from app.modules.ai.user_time import local_day
from app.modules.automation.manager import automation_manager
from app.modules.tasks.manager import task_manager
from app.modules.tasks.schemas import TaskCreate, TaskUpdate
from app.modules.tasks.status import change_task_status

from .common import (
    _deadline_arg,
    _epic_arg,
    _failed,
    _members,
    _ok,
    _resolve_assignee,
    _resolve_sprint,
    _toast,
    _uuid,
    _write,
)
from .confirm import _ask_confirmation
from .schema import (
    DATA_NOTICE,
    MAX_DELETE_TASKS,
    PRIORITIES,
    TASK_STATUSES,
    _sprint_allowed,
)

# ── tasks ─────────────────────────────────────────────────────────────────────

# Titles that are really the model talking about the tool, not a task
SUSPICIOUS_TITLES = (
    "tạo một công việc",  # vi-ok: Vietnamese user phrase
    "create a new task",
    "create task",
    "tao task",  # vi-ok: Vietnamese user phrase
    "tool description",
    "function",
    "new task",
    "untitled",
    "ai assistant",
    "taskmanager",
    "hello",
    "xin chào",  # vi-ok: Vietnamese user phrase
)


async def _after_project_end(db, task, tz) -> str:
    """A note for the model when the task's deadline falls after the project's
    end date (allowed, but the user should hear it)."""
    if not task.deadline:
        return ""
    end = await db.scalar(select(Project.end_date).where(Project.id == task.project_id))
    day = local_day(task.deadline, tz)
    if end and day and str(day) > str(end):
        return (
            f" Note: this deadline is after the project's end date ({end}); "
            "tell the user so they can move one of them."
        )
    return ""


async def _create_task(
    db, args, project_id, user, features, methodology=None, tz=None, **_
):
    title = str(args.get("title") or "").strip()
    if len(title) < 2 or any(p in title.lower() for p in SUSPICIOUS_TITLES):
        return _failed(
            "no clear task title was given; ask the user for the title",
            reason_key="chatbot.reason.invalid_input",
        )

    # Never the same open task twice (a re-sent request, or the model repeating itself)
    existing = await db.scalar(
        select(Task).where(
            Task.project_id == project_id,
            Task.is_deleted.is_(False),
            Task.status != "done",
            func.lower(Task.title) == title.lower(),
        )
    )
    if existing:
        return _failed(
            f"a task named '{existing.title}' already exists (status: {existing.status})",
            reason_key="chatbot.reason.duplicate_task",
        )

    priority = args.get("priority") or "medium"
    if priority not in PRIORITIES:
        priority = "medium"

    # (in a personal workspace task_manager assigns the task to its owner)
    assignee_id = None
    if features.get("enable_members", True) and args.get("assignee"):
        assignee_id, error = await _resolve_assignee(
            db, project_id, str(args["assignee"]), user
        )
        if error:
            return _failed(error, reason_key="chatbot.reason.member_not_found")

    epic_id, _ = (
        _epic_arg(args.get("epic_id"))
        if features.get("enable_epics", True)
        else (None, False)
    )

    phase_id = _uuid(args.get("phase_id")) if methodology == "waterfall" else None

    deadline = None
    if args.get("deadline"):
        deadline, _, error = _deadline_arg(args["deadline"], tz)
        if error:
            return _failed(
                error, reason_key="chatbot.reason.invalid_input", toast=False
            )

    sprint_id, sprint_name = None, None
    if args.get("sprint") and _sprint_allowed(features, methodology):
        sprint_id, sprint_name, error = await _resolve_sprint(
            db, project_id, args["sprint"]
        )
        if error:
            return _failed(error, reason_key="chatbot.reason.sprint_not_found")

    task_in = TaskCreate(
        title=title,
        description=args.get("description"),
        priority=priority,
        project_id=project_id,
        assignee_id=assignee_id,
        epic_id=epic_id,
        phase_id=phase_id,
        sprint_id=sprint_id,
        deadline=deadline,
    )
    background = BackgroundTasks()
    async with _write(db):
        task = await task_manager.create_task(db, task_in, creator_id=user.id)
        await db.flush()
        await automation_manager.execute_rules(
            db, task.project_id, "task.created", task
        )
        await db.refresh(task)
        # in the write block: the events (outbox) commit with the task
        await task_events.emit(db, background, "task.created", task, actor=user)
    await background()

    who = ""
    if task.assignee_id:
        assignee = await db.get(User, task.assignee_id)
        who = f", assigned to {assignee.full_name if assignee else 'a member'}"
    toast = _toast("success", "chatbot.toast.task_created", title=task.title)
    where = f", in sprint '{sprint_name}'" if sprint_name else ""
    due = f", deadline {local_day(task.deadline, tz)}" if task.deadline else ""
    late = await _after_project_end(db, task, tz)
    return _ok(
        f"created task '{task.title}' (priority {task.priority}{due}{who}{where}).{late}",
        toast,
    )


async def _update_task(
    db, args, project_id, user, features, methodology=None, tz=None, **_
):
    task = await task_manager.get_by_id(db, _uuid(args.get("task_id")))
    if not task or task.project_id != project_id:
        return _failed(
            "task not found (call list_tasks for the ID)",
            reason_key="chatbot.reason.not_found",
        )

    status = args.get("status")
    if status is not None and status not in TASK_STATUSES:
        return _failed(
            f"status must be one of {', '.join(TASK_STATUSES)}",
            reason_key="chatbot.reason.invalid_input",
            toast=False,
        )

    changes: dict = {}
    if args.get("title"):
        changes["title"] = str(args["title"]).strip()
    if args.get("priority") in PRIORITIES:
        changes["priority"] = args["priority"]
    if "deadline" in args:
        deadline, clear, error = _deadline_arg(args["deadline"], tz)
        if error:
            return _failed(
                error, reason_key="chatbot.reason.invalid_input", toast=False
            )
        if deadline or clear:
            changes["deadline"] = deadline
    if "epic_id" in args and features.get("enable_epics", True):
        epic_id, clear = _epic_arg(args["epic_id"])
        if epic_id or clear:
            changes["epic_id"] = epic_id
    if "sprint" in args and _sprint_allowed(features, methodology):
        sprint_id, _, error = await _resolve_sprint(db, project_id, args["sprint"])
        if error:
            return _failed(error, reason_key="chatbot.reason.sprint_not_found")
        if sprint_id != task.sprint_id:
            changes["sprint_id"] = sprint_id
    if "phase_id" in args and methodology == "waterfall":
        phase_id, clear = _epic_arg(args["phase_id"])  # same "none" rule
        if phase_id or clear:
            changes["phase_id"] = phase_id

    new_assignee, assign = None, False
    if "assignee" in args and features.get("enable_members", True):
        new_assignee, error = await _resolve_assignee(
            db, project_id, str(args["assignee"]), user
        )
        if error:
            return _failed(error, reason_key="chatbot.reason.member_not_found")
        assign = new_assignee != task.assignee_id

    # values the task already has are no change (the model sometimes re-sends
    # them, then said it had "updated" a task nothing happened to)
    changes = {k: v for k, v in changes.items() if getattr(task, k) != v}
    if not changes and not assign and not (status and status != task.status):
        return _ok(
            f"nothing changed: task '{task.title}' already has these values "
            f"(status: {task.status}, priority: {task.priority}, "
            f"deadline: {local_day(task.deadline, tz)}). Tell the user it was "
            "already so; do not say you updated it."
        )

    old_priority = task.priority
    background = BackgroundTasks()
    if changes or assign:
        async with _write(db):
            if changes:
                await task_manager.update(db, db_obj=task, obj_in=TaskUpdate(**changes))
            if "priority" in changes and changes["priority"] != old_priority:
                await automation_manager.execute_rules(
                    db,
                    task.project_id,
                    "task.priority_changed",
                    task,
                    context={
                        "old_priority": old_priority,
                        "new_priority": task.priority,
                    },
                )
            if assign:
                if new_assignee:
                    await task_manager.assign_task(db, task, new_assignee)
                    await automation_manager.execute_rules(
                        db, task.project_id, "task.assigned", task
                    )
                else:
                    task.assignee_id = None
            await db.flush()
            await db.refresh(task)
            # in the write block: the events (outbox) commit with the change
            await task_events.emit(
                db,
                background,
                "task.updated",
                task,
                actor=user,
                extra={"changes": changes},
            )
            if assign and task.assignee_id:
                await task_events.emit(
                    db, background, "task.assigned", task, actor=user
                )

    # The same path as moving the card: board rules, automation rules, events,
    # notifications. Raises (nothing changed) when the board rules refuse.
    if status and status != task.status:
        await change_task_status(db, background, task, status, False, user)
    await background()

    toast = _toast("success", "chatbot.toast.task_updated", title=task.title)
    late = await _after_project_end(db, task, tz)
    return _ok(
        f"updated task '{task.title}' (status: {task.status}, priority: {task.priority}, "
        f"deadline: {local_day(task.deadline, tz)}).{late}",
        toast,
    )


async def _delete_tasks(db, args, project_id, user, session_id, **_):
    task_ids = args.get("task_ids") or []
    if not task_ids:
        return _failed("task_ids is required", toast=False)
    if len(task_ids) > MAX_DELETE_TASKS:
        return _failed(
            f"at most {MAX_DELETE_TASKS} tasks can be deleted at once; ask the user which ones first",
            toast=False,
        )
    found = []
    for tid in task_ids:
        task_uuid = _uuid(tid)
        task = await task_manager.get_by_id(db, task_uuid) if task_uuid else None
        if task and task.project_id == project_id and not task.is_deleted:
            found.append(task)
    if not found:
        return _failed(
            "none of these tasks exist in this project",
            reason_key="chatbot.reason.not_found",
        )
    return await _ask_confirmation(
        {
            "kind": "delete_tasks",
            "project_id": str(project_id),
            "ids": [str(t.id) for t in found],
            "titles": [t.title for t in found],
        },
        user,
        session_id,
    )


async def _restore_task(db, args, project_id, **_):
    task_uuid = _uuid(args.get("task_id"))
    task = (
        (
            await db.execute(
                select(Task).where(Task.id == task_uuid, Task.project_id == project_id)
            )
        )
        .scalars()
        .first()
        if task_uuid
        else None
    )
    if not task:
        return _failed("task not found", reason_key="chatbot.reason.not_found")
    if not task.is_deleted:
        return _failed("this task is not deleted", toast=False)
    async with _write(db):
        task.is_deleted = False
        task.deleted_at = None
        task.deleted_by = None
        # Restore the subtasks that were deleted with it
        await db.execute(
            sa_update(Task)
            .where(Task.parent_task_id == task_uuid, Task.is_deleted.is_(True))
            .values(is_deleted=False, deleted_at=None, deleted_by=None)
        )
    toast = _toast("success", "chatbot.toast.task_restored", title=task.title)
    return _ok(f"restored task '{task.title}'", toast)


async def _list_tasks(db, args, project_id, tz=None, **_):
    try:
        limit = max(1, min(int(args.get("limit") or 20), 50))
    except (TypeError, ValueError):
        limit = 20
    query = (
        select(Task, User.full_name, Epic.name)
        .outerjoin(User, Task.assignee_id == User.id)
        .outerjoin(Epic, Task.epic_id == Epic.id)
        .where(Task.project_id == project_id)
    )
    if args.get("search"):
        query = query.where(contains_text(Task.title, str(args["search"])))
    # deleted ones too, so they can be restored
    rows = (await db.execute(query.order_by(desc(Task.created_at)).limit(limit))).all()
    if not rows:
        return "OK: no tasks found."
    lines = [
        f"- {t.title} | status: {t.status} | priority: {t.priority}"
        f" | deadline: {local_day(t.deadline, tz)} | assignee: {assignee or 'none'}"
        f" | epic: {epic or 'none'}{' | DELETED' if t.is_deleted else ''} | ID: `{t.id}`"
        for t, assignee, epic in rows
    ]
    return "OK: " + DATA_NOTICE + "\n".join(lines) + "\n(Never show IDs to the user.)"


async def _list_members(db, project_id, **_):
    members = await _members(db, project_id)
    if not members:
        return "OK: no members."
    return (
        "OK: "
        + DATA_NOTICE
        + "\n".join(f"- {m.full_name} ({m.email})" for m in members)
    )
