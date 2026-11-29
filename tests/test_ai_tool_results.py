"""
The assistant's tools report the real outcome (OK / FAILED), follow the
workspace's features, never re-create work, and keep the session usable after
a failure. Also: tool calls written as text, and the chat history order.
"""

import json
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.modules.ai import llm, tools
from app.modules.workspaces.features import feature_on, workspace_features
from tests.test_ai_llm import _chunk, _run_chat

PERSONAL = workspace_features(SimpleNamespace(type="personal", settings={}))
TEAM = workspace_features(SimpleNamespace(type="team", settings={}))


def _names(offered):
    return {t["function"]["name"] for t in offered}


def _props(offered, name):
    tool = next(t for t in offered if t["function"]["name"] == name)
    return tool["function"]["parameters"]["properties"]


def _db():
    """AsyncSession mock whose begin_nested() works as a context manager."""
    db = AsyncMock()
    db.add = MagicMock()

    @asynccontextmanager
    async def nested():
        yield

    db.begin_nested = MagicMock(side_effect=nested)
    return db


def _call(tool, /, **args):
    return {"function": {"name": tool, "arguments": json.dumps(args)}}


@pytest.fixture
def allowed():
    with patch(
        "app.modules.rbac.manager.rbac_manager.check_permission",
        AsyncMock(return_value=True),
    ):
        yield


# ── features ──────────────────────────────────────────────────────────


def test_personal_workspaces_use_the_same_feature_defaults_as_the_ui():
    assert PERSONAL["enable_sprint"] is False
    assert PERSONAL["enable_members"] is False
    assert PERSONAL["enable_ai"] is True
    assert all(TEAM.values())
    # a stored setting wins over the default
    ws = SimpleNamespace(type="personal", settings={"enable_sprint": True})
    assert feature_on(ws, "enable_sprint") is True
    assert feature_on(None, "enable_sprint") is True


def test_a_personal_workspace_gets_no_sprint_epic_member_or_rule_tools():
    offered = tools.tools_for(PERSONAL)
    assert _names(offered) == {
        "create_task",
        "update_task",
        "delete_tasks",
        "restore_task",
        "list_tasks",
    }
    # one person: no assignee to pick, no epic to choose
    assert "assignee" not in _props(offered, "create_task")
    assert "epic_id" not in _props(offered, "update_task")
    # the shared schema is not changed by filtering
    assert "assignee" in _props(tools.TOOLS_SCHEMA, "create_task")


def test_a_team_workspace_gets_every_tool():
    assert _names(tools.tools_for(TEAM)) == {
        t["function"]["name"] for t in tools.TOOLS_SCHEMA
    }


@pytest.mark.asyncio
async def test_a_tool_of_a_feature_that_is_off_is_refused(allowed):
    sprint_create = AsyncMock()
    with patch.object(tools.sprint_manager, "create", sprint_create):
        out = await tools.dispatch_tool_call(
            _call("create_sprint", name="Sprint 1"),
            uuid.uuid4(),
            SimpleNamespace(id=uuid.uuid4()),
            _db(),
            features=PERSONAL,
        )
    assert "FAILED: sprints are turned off in this workspace" in out
    assert "chatbot.reason.feature_off.enable_sprint" in out
    sprint_create.assert_not_awaited()


# ── results ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_sprint_works_and_says_ok(allowed):
    project_id = uuid.uuid4()
    db = _db()
    created = SimpleNamespace(name="Sprint 1: AI")
    create = AsyncMock(return_value=created)
    with patch.object(tools.sprint_manager, "create", create):
        out = await tools.dispatch_tool_call(
            _call("create_sprint", name="Sprint 1: AI", start_date="2026-12-01"),
            project_id,
            SimpleNamespace(id=uuid.uuid4()),
            db,
            features=TEAM,
        )
    assert "OK: created sprint 'Sprint 1: AI'" in out
    assert "chatbot.toast.sprint_created" in out
    # Sprint has no creator column: passing creator_id made every call fail
    assert create.await_args.kwargs == {
        "obj_in": create.await_args.kwargs["obj_in"],
        "project_id": project_id,
    }
    assert str(create.await_args.kwargs["obj_in"].start_date) == "2026-12-01"
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_failing_write_is_undone_in_a_savepoint_not_a_rollback(allowed):
    db = _db()
    with patch.object(
        tools.sprint_manager, "create", AsyncMock(side_effect=RuntimeError("boom"))
    ):
        out = await tools.dispatch_tool_call(
            _call("create_sprint", name="Sprint 1"),
            uuid.uuid4(),
            SimpleNamespace(id=uuid.uuid4()),
            db,
            features=TEAM,
        )
    assert out.startswith('[toast:error]{"key": "chatbot.toast.action_failed"')
    assert "FAILED: an unexpected error happened. Nothing was changed." in out
    # db.rollback() expired the loaded user and the next tool call crashed
    db.begin_nested.assert_called_once()
    db.rollback.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_refusal_explains_why_in_plain_words(allowed):
    sprint = SimpleNamespace(
        id=uuid.uuid4(), project_id=uuid.uuid4(), name="S2", is_deleted=False
    )
    refuse = AsyncMock(
        side_effect=HTTPException(status_code=400, detail="sprint.error_already_active")
    )
    with (
        patch.object(tools.sprint_manager, "get", AsyncMock(return_value=sprint)),
        patch.object(tools.sprint_manager, "start_sprint", refuse),
    ):
        out = await tools.dispatch_tool_call(
            _call("start_sprint", sprint_id=str(sprint.id)),
            sprint.project_id,
            SimpleNamespace(id=uuid.uuid4()),
            _db(),
            features=TEAM,
        )
    assert "FAILED: another sprint is already active; complete it first" in out
    assert '"reason_key": "sprint.error_already_active"' in out


@pytest.mark.asyncio
async def test_no_permission_is_a_failure_with_a_toast():
    with patch(
        "app.modules.rbac.manager.rbac_manager.check_permission",
        AsyncMock(return_value=False),
    ):
        out = await tools.dispatch_tool_call(
            _call("create_task", title="Viết báo cáo"),
            uuid.uuid4(),
            SimpleNamespace(id=uuid.uuid4()),
            _db(),
        )
    assert "FAILED: the user does not have the 'task.create' permission" in out
    assert "chatbot.reason.no_permission" in out


# ── tasks ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_same_open_task_is_never_created_twice(allowed):
    db = _db()
    db.scalar.return_value = SimpleNamespace(title="Setup CI", status="todo")
    create = AsyncMock()
    with patch.object(tools.task_manager, "create_task", create):
        out = await tools.dispatch_tool_call(
            _call("create_task", title="setup ci"),
            uuid.uuid4(),
            SimpleNamespace(id=uuid.uuid4()),
            db,
            features=TEAM,
        )
    assert "FAILED: a task named 'Setup CI' already exists" in out
    assert "chatbot.reason.duplicate_task" in out
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_personal_task_is_assigned_by_the_task_manager(allowed):
    user = SimpleNamespace(id=uuid.uuid4(), full_name="Kiet")
    db = _db()
    db.scalar.return_value = None  # no duplicate
    db.get.return_value = user
    created = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        title="Viết báo cáo",
        priority="medium",
        assignee_id=user.id,
    )
    create = AsyncMock(return_value=created)
    with (
        patch.object(tools.task_manager, "create_task", create),
        patch.object(tools.automation_manager, "execute_rules", AsyncMock()),
        patch.object(tools.task_events, "emit", AsyncMock()),
    ):
        out = await tools.dispatch_tool_call(
            _call("create_task", title="Viết báo cáo", assignee="someone"),
            created.project_id,
            user,
            db,
            features=PERSONAL,
        )
    # one person: no assignee is picked here (or taken from the model);
    # task_manager.create_task gives the task to the workspace owner
    assert create.await_args.args[1].assignee_id is None
    assert "OK: created task 'Viết báo cáo' (priority medium, assigned to Kiet)" in out


@pytest.mark.asyncio
async def test_assignee_names_are_resolved_among_project_members(allowed):
    me = SimpleNamespace(id=uuid.uuid4())
    an = SimpleNamespace(id=uuid.uuid4(), full_name="Nguyen Van An", email="an@x.io")
    binh = SimpleNamespace(id=uuid.uuid4(), full_name="Tran Binh", email="binh@x.io")
    with patch.object(tools, "_members", AsyncMock(return_value=[an, binh])):
        project_id = uuid.uuid4()
        db = _db()
        assert await tools._resolve_assignee(db, project_id, "me", me) == (me.id, None)
        assert await tools._resolve_assignee(db, project_id, "an@x.io", me) == (
            an.id,
            None,
        )
        assert await tools._resolve_assignee(db, project_id, "binh", me) == (
            binh.id,
            None,
        )
        _, error = await tools._resolve_assignee(db, project_id, "Chi", me)
        assert "no project member matches 'Chi'" in error
        _, error = await tools._resolve_assignee(db, project_id, "n", me)
        assert "matches several members" in error


@pytest.mark.asyncio
async def test_listing_rules_works_whatever_their_number(allowed):
    rules = [
        SimpleNamespace(id=uuid.uuid4(), name=f"Rule {i}", is_active=True)
        for i in range(3)
    ]
    with patch.object(
        tools.automation_manager, "list_by_project", AsyncMock(return_value=rules)
    ):
        out = await tools.dispatch_tool_call(
            _call("list_automations"),
            uuid.uuid4(),
            SimpleNamespace(id=uuid.uuid4()),
            _db(),
            features=TEAM,
        )
    # it unpacked the list into two names: only exactly 2 rules worked
    assert out.startswith("OK: ") and out.count("- Rule") == 3


# ── epics ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_epic_in_the_project(allowed):
    project_id, workspace_id = uuid.uuid4(), uuid.uuid4()
    db = _db()
    db.get.return_value = SimpleNamespace(workspace_id=workspace_id)
    create = AsyncMock(return_value=SimpleNamespace(name="Thanh toán"))
    with patch.object(tools.epic_manager, "create", create):
        out = await tools.dispatch_tool_call(
            _call("create_epic", name="Thanh toán", due_date="2026-12-31"),
            project_id,
            SimpleNamespace(id=uuid.uuid4()),
            db,
            features=TEAM,
        )
    epic_in = create.await_args.kwargs["obj_in"]
    assert (epic_in.project_id, epic_in.workspace_id) == (project_id, workspace_id)
    assert "OK: created epic 'Thanh toán'" in out
    assert "chatbot.toast.epic_created" in out


@pytest.mark.asyncio
async def test_a_workspace_wide_epic_is_not_changed_from_a_project_chat(allowed):
    epic = SimpleNamespace(id=uuid.uuid4(), project_id=None, is_deleted=False)
    update = AsyncMock()
    with (
        patch.object(tools.epic_manager, "get", AsyncMock(return_value=epic)),
        patch.object(tools.epic_manager, "update", update),
    ):
        out = await tools.dispatch_tool_call(
            _call("update_epic", epic_id=str(epic.id), status="done"),
            uuid.uuid4(),
            SimpleNamespace(id=uuid.uuid4()),
            _db(),
            features=TEAM,
        )
    assert "FAILED: this epic is shared by the whole workspace" in out
    update.assert_not_awaited()


# ── tool calls written as text ────────────────────────────────────────


def test_tool_call_text_is_hidden_and_parsed_even_when_split():
    text = (
        "Ok.\n<tool_call>\n<function=create_sprint>\n<parameter=name>\nSprint 1: AI\n"
        "</parameter>\n</function>\n</tool_call>\nDone"
    )
    f = llm.ToolCallTextFilter()
    shown = "".join(f.feed(text[i : i + 5]) for i in range(0, len(text), 5)) + f.flush()
    assert shown == "Ok.\n\nDone"
    [call] = llm.parse_text_tool_calls(f.captured, {"create_sprint"})
    assert call["function"]["name"] == "create_sprint"
    assert json.loads(call["function"]["arguments"]) == {"name": "Sprint 1: AI"}


def test_text_tool_calls_in_json_form_and_unknown_tools():
    blocks = [
        '{"name": "list_tasks", "arguments": {"limit": 5}}',
        "<function=rm_rf></function>",
    ]
    calls = llm.parse_text_tool_calls(blocks, {"list_tasks"})
    assert [c["function"]["name"] for c in calls] == ["list_tasks"]


@pytest.mark.asyncio
async def test_a_tool_call_written_as_text_is_run_not_shown():
    text, _, dispatch, _ = await _run_chat(
        [
            [
                _chunk("Mình tạo sprint nhé.<tool_call><function=create_sprint>"),
                _chunk("<parameter=name>Sprint 1</parameter></function></tool_call>"),
            ],
            [_chunk("Đã tạo Sprint 1.", finish_reason="stop")],
        ]
    )
    assert "<tool_call>" not in text and "<function" not in text
    assert [c.args[0]["function"]["name"] for c in dispatch.await_args_list] == [
        "create_sprint"
    ]


# ── chat history order ────────────────────────────────────────────────


def test_a_tool_round_saved_in_one_transaction_keeps_its_order():
    from sqlalchemy.dialects import postgresql

    from app.models.ai import AIChatMessage, chat_message_order

    sql = str(
        AIChatMessage.__table__.select()
        .order_by(*chat_message_order())
        .compile(dialect=postgresql.dialect())
    )
    order = sql.split("ORDER BY")[1]
    assert order.index("created_at") < order.index("CASE")
    # JSON null (no calls) must not count as a call
    assert "jsonb_typeof(ai_chat_messages.tool_calls)" in order
