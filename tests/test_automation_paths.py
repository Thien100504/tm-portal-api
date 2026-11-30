"""Automation rules run once, on every status path; time-based triggers fire once per mark."""

import importlib
import inspect
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.automation import time_triggers
from app.modules.tasks import schemas
from app.modules.tasks import status as status_mod

tasks_router = importlib.import_module("app.modules.tasks.router")
status_router = importlib.import_module("app.modules.tasks.status_router")


def _task(**kw):
    base = dict(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        title="Task",
        status="in_progress",
        created_by=uuid.uuid4(),
        assignee_id=None,
        auto_start=False,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _db():
    db = MagicMock()
    db.flush = AsyncMock()
    db.refresh = AsyncMock()
    db.commit = AsyncMock()
    return db


# ── one status path, rules once ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_finishing_a_task_runs_each_rule_and_unblock_once():
    task = _task()
    actor = SimpleNamespace(id=uuid.uuid4(), full_name="Me")
    starts = _task(status="todo", auto_start=True, assignee_id=uuid.uuid4())
    waits = _task(status="todo", auto_start=False, assignee_id=uuid.uuid4())

    async def move(_db, t, new_status, override=False):
        t.status = new_status
        return t

    rules = AsyncMock(return_value=1)
    emit = AsyncMock()
    notify = AsyncMock()
    db = _db()
    with (
        patch.object(
            status_mod.task_manager, "update_status", new=AsyncMock(side_effect=move)
        ),
        patch.object(
            status_mod.task_manager,
            "check_and_unblock_dependents",
            new=AsyncMock(return_value=[starts, waits]),
        ),
        patch.object(status_mod.automation_manager, "execute_rules", new=rules),
        patch.object(status_mod.task_events, "emit", new=emit),
        patch.object(status_mod.task_events, "emit_direct_notification", new=notify),
    ):
        await status_mod.change_task_status(db, MagicMock(), task, "done", False, actor)

    fired = [(c.args[2], c.args[3].id) for c in rules.await_args_list]
    # the finished task: its status rules once
    assert fired.count(("task.status_changed", task.id)) == 1
    # auto_start dependent: started, with its own status rules, and unblocked rules
    assert starts.status == "in_progress"
    assert fired.count(("task.status_changed", starts.id)) == 1
    assert fired.count(("task.unblocked", starts.id)) == 1
    # the other dependent waits (a note on it) and gets its unblocked rules once
    assert waits.status == "todo"
    assert fired.count(("task.unblocked", waits.id)) == 1
    assert db.add.call_count == 1  # the "all blocking tasks are done" comment

    events = [c.args[2] for c in emit.await_args_list]
    assert events.count("task.completed") == 1
    assert events.count("task.unblocked") == 2
    titles = [c.kwargs["title_key"] for c in notify.await_args_list]
    assert titles.count("notification.task.completed") == 1  # to the creator
    assert titles.count("notification.task.unblocked") == 2  # to each assignee


@pytest.mark.asyncio
async def test_dropping_a_card_in_another_column_takes_the_status_path():
    task = _task(status="todo")
    change = AsyncMock()
    emit = AsyncMock()
    with (
        patch.object(
            status_router.task_manager, "get_by_id", new=AsyncMock(return_value=task)
        ),
        patch.object(
            status_router,
            "require_project_permission",
            new=MagicMock(return_value=AsyncMock()),
        ),
        patch.object(
            status_router.rbac_manager,
            "check_permission",
            new=AsyncMock(return_value=False),
        ),
        patch.object(
            status_router.task_manager,
            "update_position",
            new=AsyncMock(return_value=task),
        ),
        patch.object(status_router, "_change_status", new=change),
        patch.object(status_router.task_events, "emit", new=emit),
    ):
        await status_router.update_task_position(
            task.id,
            schemas.TaskPositionUpdate(status="done"),
            MagicMock(),
            _db(),
            MagicMock(),
        )
    change.assert_awaited_once()
    emit.assert_not_awaited()  # the status path already told everyone


@pytest.mark.asyncio
async def test_reordering_within_a_column_is_not_a_status_change():
    task = _task(status="todo")
    change = AsyncMock()
    emit = AsyncMock()
    with (
        patch.object(
            status_router.task_manager, "get_by_id", new=AsyncMock(return_value=task)
        ),
        patch.object(
            status_router,
            "require_project_permission",
            new=MagicMock(return_value=AsyncMock()),
        ),
        patch.object(
            status_router.rbac_manager,
            "check_permission",
            new=AsyncMock(return_value=False),
        ),
        patch.object(
            status_router.task_manager,
            "update_position",
            new=AsyncMock(return_value=task),
        ),
        patch.object(status_router, "_change_status", new=change),
        patch.object(status_router.task_events, "emit", new=emit),
    ):
        await status_router.update_task_position(
            task.id,
            schemas.TaskPositionUpdate(status="todo"),
            MagicMock(),
            _db(),
            MagicMock(),
        )
    change.assert_not_awaited()
    emit.assert_awaited_once()


def test_the_worker_no_longer_runs_rules_for_task_events():
    """Rules for task events run in the API; running them again in the worker ran
    every rule twice and unblocked dependents once per notified person."""
    worker = importlib.import_module("app.workers.automation_worker")
    src = inspect.getsource(worker)
    assert "basic_consume" not in src
    assert "execute_rules" not in src
    assert "scan_time_triggers" in src


# ── time-based triggers ──────────────────────────────────────────────────────


def _scan_db(tasks_by_query):
    db = _db()

    async def execute(query):
        result = MagicMock()
        result.scalars.return_value.all.return_value = tasks_by_query[query]
        return result

    db.execute = AsyncMock(side_effect=execute)

    @asynccontextmanager
    async def nested():
        yield

    db.begin_nested = nested
    return db


@pytest.mark.asyncio
async def test_each_time_trigger_fires_once_per_mark():
    due = _task(deadline=datetime.now(UTC) + timedelta(hours=3))
    already = _task(deadline=datetime.now(UTC) + timedelta(hours=5))
    db = _scan_db({"q": [due, already]})
    claim = AsyncMock(side_effect=lambda _db, t, trig, mark: t is due)
    rules = AsyncMock(return_value=1)
    remind = AsyncMock()
    with (
        patch.object(
            time_triggers,
            "_candidates",
            return_value={"task.due_soon": ("q", lambda t: t.deadline.isoformat())},
        ),
        patch.object(time_triggers, "_claim", new=claim),
        patch.object(time_triggers.automation_manager, "execute_rules", new=rules),
        patch.object(time_triggers, "_remind", new=remind),
    ):
        fired = await time_triggers.scan_time_triggers(db)

    assert fired == {"task.due_soon": 1}
    rules.assert_awaited_once()
    assert rules.await_args.args[2:4] == ("task.due_soon", due)
    remind.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_failing_task_does_not_stop_the_scan():
    bad, good = _task(), _task()
    db = _scan_db({"q": [bad, good]})

    async def rules(_db, _project, _trigger, task, **kw):
        if task is bad:
            raise RuntimeError("boom")
        return 1

    remind = AsyncMock()
    with (
        patch.object(
            time_triggers,
            "_candidates",
            return_value={"task.stale": ("q", lambda t: "m")},
        ),
        patch.object(time_triggers, "_claim", new=AsyncMock(return_value=True)),
        patch.object(
            time_triggers.automation_manager,
            "execute_rules",
            new=AsyncMock(side_effect=rules),
        ),
        patch.object(time_triggers, "_remind", new=remind),
    ):
        fired = await time_triggers.scan_time_triggers(db)

    assert fired == {"task.stale": 1}
    assert remind.await_args.args[1] is good


def test_time_trigger_windows():
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    sql = {
        trigger: str(query.compile(compile_kwargs={"literal_binds": True}))
        for trigger, (query, _) in time_triggers._candidates(now).items()
    }
    # due soon: from now to 24 h ahead; overdue: missed within the last 7 days
    assert "'2026-11-30 12:00:00+00:00'" in sql["task.due_soon"]
    assert "'2026-11-22 12:00:00+00:00'" in sql["task.overdue"]
    # stale: nothing changed for 5 days
    assert "'2026-11-24 12:00:00+00:00'" in sql["task.stale"]
    for query in sql.values():
        assert "tasks.status != 'done'" in query
        assert "projects.is_deleted IS false" in query


def test_only_due_soon_and_overdue_send_reminders():
    assert set(time_triggers.REMINDERS) == {"task.due_soon", "task.overdue"}
