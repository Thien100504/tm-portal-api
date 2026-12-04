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

from app.events.task_events import task_events
from app.modules.ai import llm, tools
from app.modules.automation.manager import automation_manager
from app.modules.epics.manager import epic_manager
from app.modules.phases.manager import phase_manager
from app.modules.sprints.manager import sprint_manager
from app.modules.tasks.manager import task_manager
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
        "update_project",  # the owner edits their own project's details
    }
    # one person: no assignee to pick, no epic to choose
    assert "assignee" not in _props(offered, "create_task")
    assert "epic_id" not in _props(offered, "update_task")
    # the shared schema is not changed by filtering
    assert "assignee" in _props(tools.TOOLS_SCHEMA, "create_task")


def test_a_team_workspace_gets_every_tool_of_its_way_of_working():
    every = {t["function"]["name"] for t in tools.TOOLS_SCHEMA}
    # scrum: sprints, no phases
    assert _names(tools.tools_for(TEAM, "scrum")) == every - tools.PHASE_TOOLS
    # kanban: the board alone, neither sprints nor phases
    assert (
        _names(tools.tools_for(TEAM, "kanban"))
        == every - tools.PHASE_TOOLS - tools.SPRINT_TOOLS
    )
    # waterfall: phases instead of sprints, and tasks can be put in a phase
    waterfall = tools.tools_for(TEAM, "waterfall")
    assert _names(waterfall) == every - tools.SPRINT_TOOLS
    assert "phase_id" in _props(waterfall, "create_task")
    assert "phase_id" not in _props(tools.tools_for(TEAM, "kanban"), "update_task")


@pytest.mark.asyncio
async def test_phase_and_sprint_tools_follow_the_project(allowed):
    sprint = await tools.dispatch_tool_call(
        _call("create_sprint", name="S1"),
        uuid.uuid4(),
        SimpleNamespace(id=uuid.uuid4()),
        _db(),
        features=TEAM,
        methodology="waterfall",
    )
    assert "FAILED: this is a Waterfall project" in sprint
    phase = await tools.dispatch_tool_call(
        _call("list_phases"),
        uuid.uuid4(),
        SimpleNamespace(id=uuid.uuid4()),
        _db(),
        features=TEAM,
        methodology="kanban",
    )
    assert "FAILED: this project uses kanban, not Waterfall phases" in phase


def _offered(features, methodology):
    return {t["function"]["name"] for t in tools.tools_for(features, methodology)}


def _task_props(features, methodology):
    [create] = [
        t
        for t in tools.tools_for(features, methodology)
        if t["function"]["name"] == "create_task"
    ]
    return set(create["function"]["parameters"]["properties"])


def test_only_scrum_projects_get_sprint_tools():
    assert tools.SPRINT_TOOLS <= _offered(TEAM, "scrum")
    for methodology in ("kanban", "waterfall"):
        assert not tools.SPRINT_TOOLS & _offered(TEAM, methodology), methodology
        assert "sprint" not in _task_props(TEAM, methodology), methodology
    assert "sprint" in _task_props(TEAM, "scrum")
    # a workspace without sprints: not even for Scrum
    assert not tools.SPRINT_TOOLS & _offered({**TEAM, "enable_sprint": False}, "scrum")


@pytest.mark.parametrize(
    "features, methodology, allowed",
    [
        (TEAM, "scrum", True),
        (TEAM, "kanban", False),
        (TEAM, "waterfall", False),
        ({**TEAM, "enable_sprint": False}, "scrum", False),
        (TEAM, None, True),  # older callers without a methodology
    ],
)
def test_sprint_allowed(features, methodology, allowed):
    assert tools.schema._sprint_allowed(features, methodology) is allowed


@pytest.mark.asyncio
async def test_sprint_tool_in_a_kanban_project_is_explained(allowed):
    out = await tools.dispatch_tool_call(
        _call("create_sprint", name="S1"),
        uuid.uuid4(),
        SimpleNamespace(id=uuid.uuid4()),
        _db(),
        features=TEAM,
        methodology="kanban",
    )
    assert "FAILED: this is a Kanban project" in out
    assert "sprint.error_not_scrum" in out


@pytest.mark.asyncio
async def test_the_phase_gate_is_explained_and_only_overridden_on_request(allowed):
    from fastapi import HTTPException

    project_id = uuid.uuid4()
    phase = SimpleNamespace(id=uuid.uuid4(), project_id=project_id, name="Design")
    db = _db()
    db.get.return_value = phase
    gate = AsyncMock(
        side_effect=HTTPException(
            status_code=400, detail="phase.error_previous_not_done"
        )
    )
    with patch.object(phase_manager, "start", gate):
        out = await tools.dispatch_tool_call(
            _call("start_phase", phase_id=str(phase.id)),
            project_id,
            SimpleNamespace(id=uuid.uuid4()),
            db,
            features=TEAM,
            methodology="waterfall",
        )
    assert "FAILED: the phases before it are not done yet" in out
    assert "ask the user whether to start it anyway" in out
    assert gate.await_args.args[2] is False  # no override unless asked

    ok = AsyncMock()
    with patch.object(phase_manager, "start", ok):
        out = await tools.dispatch_tool_call(
            _call("start_phase", phase_id=str(phase.id), override=True),
            project_id,
            SimpleNamespace(id=uuid.uuid4()),
            db,
            features=TEAM,
            methodology="waterfall",
        )
    assert "OK: started phase 'Design'" in out and "chatbot.toast.phase_started" in out
    assert ok.await_args.args[2] is True


@pytest.mark.asyncio
async def test_a_tool_of_a_feature_that_is_off_is_refused(allowed):
    sprint_create = AsyncMock()
    with patch.object(sprint_manager, "create", sprint_create):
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
    with patch.object(sprint_manager, "create", create):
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
        sprint_manager, "create", AsyncMock(side_effect=RuntimeError("boom"))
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
        patch.object(sprint_manager, "get", AsyncMock(return_value=sprint)),
        patch.object(sprint_manager, "start_sprint", refuse),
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
    with patch.object(task_manager, "create_task", create):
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
        deadline=None,
        assignee_id=user.id,
    )
    create = AsyncMock(return_value=created)
    with (
        patch.object(task_manager, "create_task", create),
        patch.object(automation_manager, "execute_rules", AsyncMock()),
        patch.object(task_events, "emit", AsyncMock()),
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
    with patch.object(tools.common, "_members", AsyncMock(return_value=[an, binh])):
        project_id = uuid.uuid4()
        db = _db()
        assert await tools.common._resolve_assignee(db, project_id, "me", me) == (
            me.id,
            None,
        )
        assert await tools.common._resolve_assignee(db, project_id, "an@x.io", me) == (
            an.id,
            None,
        )
        assert await tools.common._resolve_assignee(db, project_id, "binh", me) == (
            binh.id,
            None,
        )
        _, error = await tools.common._resolve_assignee(db, project_id, "Chi", me)
        assert "no project member matches 'Chi'" in error
        _, error = await tools.common._resolve_assignee(db, project_id, "n", me)
        assert "matches several members" in error


@pytest.mark.asyncio
async def test_listing_rules_works_whatever_their_number(allowed):
    rules = [
        SimpleNamespace(id=uuid.uuid4(), name=f"Rule {i}", is_active=True)
        for i in range(3)
    ]
    with patch.object(
        automation_manager, "list_by_project", AsyncMock(return_value=rules)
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
    with patch.object(epic_manager, "create", create):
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
        patch.object(epic_manager, "get", AsyncMock(return_value=epic)),
        patch.object(epic_manager, "update", update),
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


@pytest.mark.asyncio
async def test_a_waterfall_project_prompt_lists_its_phases():
    from app.modules.ai import service as ai_service
    from tests.test_ai_llm import _Stream

    user = SimpleNamespace(id=uuid.uuid4())
    project_id = uuid.uuid4()
    db = AsyncMock()
    db.add = MagicMock()
    db.get.return_value = SimpleNamespace(user_id=user.id, project_id=project_id)
    row = MagicMock()
    row.one_or_none.return_value = (
        SimpleNamespace(name="Thesis", methodology="waterfall"),
        SimpleNamespace(type="team", settings={}),
    )
    db.execute.return_value = row
    redis_client = AsyncMock()
    redis_client.get.return_value = json.dumps(
        {
            "total_tasks": 2,
            "done_tasks": 1,
            "overdue_tasks": 0,
            "sprint_info": "No active sprint",
            "task_lines": [],
            "completion_pct": 50,
        }
    )
    create = AsyncMock(return_value=_Stream([_chunk("ok", finish_reason="stop")]))
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    phases = [
        {
            "position": 0,
            "name": "Requirements",
            "status": "done",
            "done_count": 2,
            "task_count": 2,
        },
        {
            "position": 1,
            "name": "Design",
            "status": "in_progress",
            "done_count": 0,
            "task_count": 3,
        },
    ]
    with (
        patch.object(llm, "is_configured", return_value=True),
        patch.object(llm, "async_client", return_value=client),
        patch.object(llm, "chat_model", return_value="m"),
        patch("redis.asyncio.from_url", return_value=redis_client),
        patch.object(ai_service.chat, "get_chat_messages", AsyncMock(return_value=[])),
        patch(
            "app.modules.phases.manager.phase_manager.list_phases",
            AsyncMock(return_value=phases),
        ),
    ):
        async for _ in ai_service.chat_with_project(
            db, project_id, uuid.uuid4(), "what next?", user, lang="en"
        ):
            pass
    kwargs = create.await_args.kwargs
    prompt = kwargs["messages"][0]["content"]
    assert "Way of working: Waterfall" in prompt
    assert (
        "Phases: 1. Requirements (done, 2/2 done) -> 2. Design (in_progress, 0/3 done)"
        in prompt
    )
    assert "5b. WATERFALL" in prompt and "phases" in prompt
    names = {t["function"]["name"] for t in kwargs["tools"]}
    assert tools.PHASE_TOOLS <= names and not (tools.SPRINT_TOOLS & names)


def _sprints():
    return [
        SimpleNamespace(id=uuid.uuid4(), name="Sprint 1", status="completed"),
        SimpleNamespace(id=uuid.uuid4(), name="Sprint 2", status="active"),
        SimpleNamespace(id=uuid.uuid4(), name="Sprint 3 - payments", status="planning"),
    ]


@pytest.mark.asyncio
async def test_sprints_are_found_by_name_current_or_backlog():
    s1, s2, s3 = sprints = _sprints()
    with patch.object(
        sprint_manager, "get_sprints_by_project", AsyncMock(return_value=sprints)
    ):
        resolve = lambda value: tools.common._resolve_sprint(_db(), uuid.uuid4(), value)  # noqa: E731
        assert await resolve("current") == (s2.id, "Sprint 2", None)
        assert await resolve("payments") == (s3.id, s3.name, None)
        assert await resolve("backlog") == (None, None, None)
        assert "is completed" in (await resolve("sprint 1"))[2]
        assert "matches several sprints" in (await resolve("sprint"))[2]
        assert "no sprint matches" in (await resolve("Sprint 9"))[2]


@pytest.mark.asyncio
async def test_create_task_in_the_current_sprint(allowed):
    sprints = _sprints()
    db = _db()
    db.scalar.return_value = None  # no duplicate
    created = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        title="Pay",
        priority="high",
        deadline=None,
        assignee_id=None,
    )
    create = AsyncMock(return_value=created)
    with (
        patch.object(
            sprint_manager,
            "get_sprints_by_project",
            AsyncMock(return_value=sprints),
        ),
        patch.object(task_manager, "create_task", create),
        patch.object(automation_manager, "execute_rules", AsyncMock()),
        patch.object(task_events, "emit", AsyncMock()),
    ):
        out = await tools.dispatch_tool_call(
            _call("create_task", title="Pay", priority="high", sprint="current"),
            created.project_id,
            SimpleNamespace(id=uuid.uuid4()),
            db,
            features=TEAM,
            methodology="scrum",
        )
    assert create.await_args.args[1].sprint_id == sprints[1].id
    assert "in sprint 'Sprint 2'" in out


def test_sprint_parameter_only_where_sprints_are_used():
    assert "sprint" in _props(tools.tools_for(TEAM, "scrum"), "create_task")
    assert "sprint" not in _props(tools.tools_for(TEAM, "waterfall"), "create_task")
    assert "sprint" not in _props(tools.tools_for(PERSONAL, "kanban"), "update_task")
