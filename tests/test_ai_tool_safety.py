"""Safety properties of the assistant's tools: it acts with the user's own
permissions, never deletes without the user's click, respects the project's
methodology and archived state."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.modules.ai import pending_actions, tools
from app.modules.tasks.manager import task_manager


def _call(tool, **args):
    return {"function": {"name": tool, "arguments": json.dumps(args)}}


USER = SimpleNamespace(id=uuid.uuid4())
PID = uuid.uuid4()


@pytest.mark.asyncio
async def test_a_write_tool_needs_the_users_permission():
    handler = AsyncMock(return_value="OK")
    with (
        patch(
            "app.modules.rbac.manager.rbac_manager.check_permission",
            AsyncMock(return_value=False),
        ),
        patch.dict(tools._HANDLERS, {"create_task": handler}),
    ):
        out = await tools.dispatch_tool_call(
            _call("create_task", title="x"), PID, USER, MagicMock()
        )
    assert "FAILED:" in out and "permission" in out
    handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_with_the_permission_the_handler_runs():
    handler = AsyncMock(return_value="OK: done")
    with (
        patch(
            "app.modules.rbac.manager.rbac_manager.check_permission",
            AsyncMock(return_value=True),
        ),
        patch.dict(tools._HANDLERS, {"create_task": handler}),
    ):
        assert (
            await tools.dispatch_tool_call(
                _call("create_task", title="x"), PID, USER, MagicMock()
            )
            == "OK: done"
        )
    assert handler.await_args.kwargs["user"] is USER


@pytest.mark.asyncio
async def test_archived_project_refuses_writes():
    with patch(
        "app.modules.rbac.manager.rbac_manager.check_permission",
        AsyncMock(return_value=True),
    ) as perm:
        out = await tools.dispatch_tool_call(
            _call("create_task", title="x"), PID, USER, MagicMock(), archived=True
        )
    assert "archived" in out
    perm.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name, methodology, reason",
    [
        ("create_phase", "scrum", "phase.error_not_waterfall"),
        ("create_sprint", "waterfall", "chatbot.reason.waterfall_no_sprints"),
        ("create_sprint", "kanban", "sprint.error_not_scrum"),
    ],
)
async def test_tools_follow_the_methodology(name, methodology, reason):
    out = await tools.dispatch_tool_call(
        _call(name, name="x"), PID, USER, MagicMock(), methodology=methodology
    )
    assert "FAILED:" in out and reason in out


@pytest.mark.asyncio
async def test_bad_arguments_and_unknown_tools():
    bad = {"function": {"name": "create_task", "arguments": "{not json"}}
    assert (await tools.dispatch_tool_call(bad, PID, USER, MagicMock())).startswith(
        "FAILED"
    )
    assert "no tool" in await tools.dispatch_tool_call(
        _call("launch_rocket"), PID, USER, MagicMock()
    )


@pytest.mark.asyncio
async def test_a_handler_refusal_becomes_a_failed_result():
    with (
        patch(
            "app.modules.rbac.manager.rbac_manager.check_permission",
            AsyncMock(return_value=True),
        ),
        patch.dict(
            tools._HANDLERS,
            {
                "create_task": AsyncMock(
                    side_effect=HTTPException(400, "task.error_invalid_sprint")
                )
            },
        ),
    ):
        out = await tools.dispatch_tool_call(
            _call("create_task", title="x"), PID, USER, MagicMock()
        )
    assert "FAILED:" in out


# ── deletes only on the user's click ──


@pytest.mark.asyncio
async def test_delete_tool_only_asks_for_confirmation():
    task = SimpleNamespace(
        id=uuid.uuid4(), project_id=PID, is_deleted=False, title="Viết API"
    )
    with (
        patch.object(task_manager, "get_by_id", AsyncMock(return_value=task)),
        patch.object(pending_actions, "save", AsyncMock(return_value="tok123")) as save,
    ):
        out = await tools._delete_tasks(
            MagicMock(),
            {"task_ids": [str(task.id)]},
            PID,
            USER,
            session_id=uuid.uuid4(),
        )
    assert task.is_deleted is False  # nothing deleted yet
    assert "[confirm]" in out and "tok123" in out and "do not say it was deleted" in out
    saved = save.await_args.args[0]
    assert saved["ids"] == [str(task.id)] and saved["user_id"] == str(USER.id)


@pytest.mark.asyncio
async def test_delete_limits_and_foreign_tasks():
    out = await tools._delete_tasks(
        MagicMock(),
        {"task_ids": [str(uuid.uuid4())] * (tools.MAX_DELETE_TASKS + 1)},
        PID,
        USER,
        session_id=uuid.uuid4(),
    )
    assert "FAILED:" in out
    other = SimpleNamespace(
        id=uuid.uuid4(), project_id=uuid.uuid4(), is_deleted=False, title="x"
    )
    with patch.object(task_manager, "get_by_id", AsyncMock(return_value=other)):
        out = await tools._delete_tasks(
            MagicMock(),
            {"task_ids": [str(other.id)]},
            PID,
            USER,
            session_id=uuid.uuid4(),
        )
    assert "FAILED:" in out  # a task of another project cannot be targeted


@pytest.mark.asyncio
async def test_no_confirmation_without_a_chat_session():
    out = await tools.confirm._ask_confirmation(
        {"kind": "delete_tasks", "titles": ["x"]}, USER, None
    )
    assert "FAILED:" in out


@pytest.mark.asyncio
async def test_confirmed_delete_checks_the_permission_again():
    db = MagicMock(get=AsyncMock(return_value=SimpleNamespace(status="active")))
    action = {
        "kind": "delete_tasks",
        "project_id": str(PID),
        "ids": [str(uuid.uuid4())],
    }
    with patch(
        "app.modules.rbac.manager.rbac_manager.check_permission",
        AsyncMock(return_value=False),
    ):
        with pytest.raises(HTTPException) as e:
            await tools.execute_pending(db, action, USER)
    assert e.value.status_code == 403


@pytest.mark.asyncio
async def test_confirmed_delete_refused_on_an_archived_project():
    db = MagicMock(get=AsyncMock(return_value=SimpleNamespace(status="archived")))
    with pytest.raises(HTTPException) as e:
        await tools.execute_pending(
            db, {"kind": "delete_tasks", "project_id": str(PID), "ids": []}, USER
        )
    assert e.value.status_code == 409


@pytest.mark.asyncio
async def test_confirmed_delete_soft_deletes_tasks_of_this_project_only():
    mine = SimpleNamespace(id=uuid.uuid4(), project_id=PID, is_deleted=False)
    theirs = SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4(), is_deleted=False)
    db = MagicMock(
        get=AsyncMock(return_value=SimpleNamespace(status="active")),
        execute=AsyncMock(),
        commit=AsyncMock(),
    )
    by_id = {mine.id: mine, theirs.id: theirs}
    with (
        patch(
            "app.modules.rbac.manager.rbac_manager.check_permission",
            AsyncMock(return_value=True),
        ),
        patch.object(
            task_manager,
            "get_by_id",
            AsyncMock(side_effect=lambda _db, i: by_id.get(i)),
        ),
    ):
        res = await tools.execute_pending(
            db,
            {
                "kind": "delete_tasks",
                "project_id": str(PID),
                "ids": [str(mine.id), str(theirs.id)],
            },
            USER,
        )
    assert res == {"kind": "delete_tasks", "count": 1}
    assert (
        mine.is_deleted is True
        and mine.deleted_by == USER.id
        and theirs.is_deleted is False
    )


def test_priorities_match_the_board():
    assert tools.PRIORITIES == ["low", "medium", "high"]
