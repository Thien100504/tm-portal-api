"""Where a task / sprint event goes (board, people, RabbitMQ) and the
automation-worker loop."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.events import sprint_events, task_events
from app.events import pipeline as pl


@pytest.fixture(autouse=True)
def no_audit_write():
    with patch.object(pl, "_spawn", lambda coro: coro.close()):
        yield


def _people():
    actor = SimpleNamespace(id=uuid.uuid4(), full_name="Thiện")
    assignee, creator = uuid.uuid4(), uuid.uuid4()
    return actor, assignee, creator


def _db(project_chat=None):
    db = MagicMock()
    users = {}

    async def get(model, key):
        if model.__name__ == "Project":
            return SimpleNamespace(telegram_chat_id=project_chat)
        return users.setdefault(
            key, SimpleNamespace(id=key, email=f"{key}@x", telegram_chat_id=None)
        )

    db.get = get
    return db


@pytest.mark.asyncio
async def test_task_created_reaches_the_board_and_the_people_involved():
    actor, assignee, creator = _people()
    task = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        title="Viết API",
        assignee_id=assignee,
        created_by=creator,
    )
    bg = MagicMock()
    with patch.object(
        task_events.manager, "broadcast_to_project", AsyncMock()
    ) as board:
        await task_events.task_events.emit(_db(), bg, "task.created", task, actor)
    msg = board.await_args.args[1]
    assert (
        msg["action"] == "invalidate"
        and msg["entity"] == "tasks"
        and msg["actor_id"] == str(actor.id)
    )
    sent = {c.args[2]["user_id"]: c.args[2] for c in bg.add_task.call_args_list}
    assert set(sent) == {str(assignee), str(creator)}  # not the actor
    assert (
        sent[str(assignee)]["title_key"] == "notification.task.created"
        and sent[str(assignee)]["entity_type"] == "task"
    )


@pytest.mark.asyncio
async def test_assignment_goes_to_external_channels_only():
    actor, assignee, _ = _people()
    task = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        title="x",
        assignee_id=assignee,
        created_by=actor.id,
    )
    bg = MagicMock()
    with patch.object(task_events.manager, "broadcast_to_project", AsyncMock()):
        await task_events.task_events.emit(_db(), bg, "task.assigned", task, actor)
    (call,) = bg.add_task.call_args_list
    assert call.args[2]["channels"] == [
        "email",
        "telegram",
    ]  # the in-app one is sent directly


@pytest.mark.asyncio
async def test_deleted_task_only_updates_the_board():
    actor, assignee, _ = _people()
    task = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        title="x",
        assignee_id=assignee,
        created_by=None,
    )
    bg = MagicMock()
    with patch.object(
        task_events.manager, "broadcast_to_project", AsyncMock()
    ) as board:
        await task_events.task_events.emit(_db(), bg, "task.deleted", task, actor)
    board.assert_awaited_once()
    bg.add_task.assert_not_called()


@pytest.mark.asyncio
async def test_comment_event_refreshes_the_comments_of_that_task():
    actor, assignee, _ = _people()
    task = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        title="x",
        assignee_id=assignee,
        created_by=None,
    )
    with patch.object(
        task_events.manager, "broadcast_to_project", AsyncMock()
    ) as board:
        await task_events.task_events.emit(
            _db(), MagicMock(), "task.commented", task, actor, extra={"comment": "hi"}
        )
    msg = board.await_args.args[1]
    assert msg["entity"] == "comments" and msg["task_id"] == str(task.id)


@pytest.mark.asyncio
async def test_sprint_started_tells_members_and_the_group_chat():
    actor = SimpleNamespace(id=uuid.uuid4(), full_name="Thiện")
    member = uuid.uuid4()
    sprint = SimpleNamespace(
        id=uuid.uuid4(), project_id=uuid.uuid4(), name="Sprint 3", goal="Thanh toán"
    )
    db = _db(project_chat="-100")
    res = MagicMock()
    res.all.return_value = [(member,), (actor.id,)]
    db.execute = AsyncMock(return_value=res)
    bg = MagicMock()
    with (
        patch.object(
            sprint_events.manager, "broadcast_to_project", AsyncMock()
        ) as board,
        patch.object(sprint_events.notif_svc, "create_and_push", AsyncMock()) as push,
    ):
        await sprint_events.sprint_events.emit(db, bg, "sprint.started", sprint, actor)
    assert board.await_args.args[1]["entity"] == "sprints"
    assert [c.kwargs["user_id"] for c in push.await_args_list] == [
        member
    ]  # not the actor
    payload = bg.add_task.call_args.args[2]
    assert payload["telegram_chat_id"] == "-100" and payload["channels"] == ["telegram"]


@pytest.mark.asyncio
async def test_sprint_completed_also_refreshes_tasks_and_created_is_quiet():
    actor = SimpleNamespace(id=uuid.uuid4(), full_name="A")
    sprint = SimpleNamespace(
        id=uuid.uuid4(), project_id=uuid.uuid4(), name="S", goal=None
    )
    db = _db()
    res = MagicMock()
    res.all.return_value = []
    db.execute = AsyncMock(return_value=res)
    with patch.object(
        sprint_events.manager, "broadcast_to_project", AsyncMock()
    ) as board:
        await sprint_events.sprint_events.emit(
            db, MagicMock(), "sprint.completed", sprint, actor
        )
    assert [c.args[1]["entity"] for c in board.await_args_list] == ["sprints", "tasks"]
    bg = MagicMock()
    with (
        patch.object(sprint_events.manager, "broadcast_to_project", AsyncMock()),
        patch.object(sprint_events.notif_svc, "create_and_push", AsyncMock()) as push,
    ):
        await sprint_events.sprint_events.emit(db, bg, "sprint.created", sprint, actor)
    push.assert_not_awaited()
    bg.add_task.assert_not_called()


# ── automation-worker ──


@pytest.mark.asyncio
async def test_worker_scan_runs_everything_and_survives_errors():
    from app.workers import automation_worker as aw

    calls = []

    async def scan():
        calls.append("scan")
        if len(calls) == 1:
            raise RuntimeError("db hiccup")
        aw._stop.set()
        return {"task.overdue": 1}

    with patch.object(aw, "scan_once", scan), patch.object(aw, "SCAN_INTERVAL", 0):
        aw._stop.clear()
        await aw.run()
    assert calls == ["scan", "scan"]  # an error does not stop the loop
    aw._stop.clear()


def test_worker_removes_the_legacy_queue_and_tolerates_rabbitmq_down():
    from app.workers import automation_worker as aw

    conn = MagicMock()
    with patch.object(aw.pika, "BlockingConnection", return_value=conn):
        aw._delete_legacy_queue()
    conn.channel.return_value.queue_delete.assert_called_once_with(
        queue=aw.LEGACY_QUEUE
    )
    conn.close.assert_called_once()
    with patch.object(
        aw.pika, "BlockingConnection", side_effect=ConnectionError("down")
    ):
        aw._delete_legacy_queue()  # logged, not raised


def test_worker_main_starts_the_loop():
    from app.workers import automation_worker as aw

    with (
        patch.object(aw, "_delete_legacy_queue") as legacy,
        patch.object(aw.asyncio, "run") as run,
    ):
        aw.main()
    legacy.assert_called_once()
    run.assert_called_once()
    run.call_args.args[0].close()
