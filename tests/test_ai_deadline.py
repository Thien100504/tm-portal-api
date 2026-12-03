"""
The assistant sets deadlines (as the end of the user's day, like the task form),
shows them with the year in the user's time zone, says so when an update changes
nothing, and never shows Chinese, Japanese or Korean words in a chat reply.
"""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest

from app.events.task_events import task_events
from app.modules.ai import llm, tools
from app.modules.ai.tools.common import _deadline_arg
from app.modules.ai.user_time import local_day
from app.modules.automation.manager import automation_manager
from app.modules.tasks.manager import task_manager
from tests.test_ai_llm import _chunk, _run_chat
from tests.test_ai_tool_results import TEAM, _call, _db, allowed  # noqa: F401

VN = "Asia/Ho_Chi_Minh"


def test_a_date_is_the_end_of_that_day_in_the_users_time_zone():
    deadline, clear, error = _deadline_arg("2026-12-10", VN)
    assert not clear and error is None
    assert deadline == datetime(2026, 12, 10, 23, 59, 59, tzinfo=ZoneInfo(VN))
    assert deadline.astimezone(UTC) == datetime(2026, 12, 10, 16, 59, 59, tzinfo=UTC)
    # a full timestamp is read as its date
    assert _deadline_arg("2026-12-10T08:00:00Z", VN)[0].day == 10
    assert _deadline_arg("none", VN) == (None, True, None)
    assert _deadline_arg("next friday", VN)[2].startswith("deadline must be a date")


def test_deadlines_are_shown_as_the_users_date_with_the_year():
    late_evening_utc = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    assert local_day(late_evening_utc, VN) == "2026-12-11"  # already the 11th there
    assert local_day(late_evening_utc, "America/New_York") == "2026-12-10"
    assert local_day(late_evening_utc, "Not/AZone") == "2026-12-11"  # default zone
    assert local_day(None, VN) == "none"


def _task(**kw):
    values = dict(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        title="Lỗi: bấm 'Thanh toán' 2 lần",
        status="todo",
        priority="high",
        deadline=datetime(2026, 1, 1, 16, 59, 59, tzinfo=UTC),
        assignee_id=None,
        sprint_id=None,
        epic_id=None,
        phase_id=None,
    )
    values.update(kw)
    return SimpleNamespace(**values)


async def _update(task, tz=VN, **args):
    async def apply(db, db_obj, obj_in):
        for key, value in obj_in.model_dump(exclude_unset=True).items():
            setattr(db_obj, key, value)
        return db_obj

    update = AsyncMock(side_effect=apply)
    with (
        patch.object(task_manager, "get_by_id", AsyncMock(return_value=task)),
        patch.object(task_manager, "update", update),
        patch.object(automation_manager, "execute_rules", AsyncMock()),
        patch.object(task_events, "emit", AsyncMock()),
    ):
        out = await tools.dispatch_tool_call(
            _call("update_task", task_id=str(task.id), **args),
            task.project_id,
            SimpleNamespace(id=uuid.uuid4()),
            _db(),
            features=TEAM,
            tz=tz,
        )
    return out, update


@pytest.mark.asyncio
async def test_update_task_moves_the_deadline(allowed):  # noqa: F811
    task = _task()
    out, update = await _update(task, deadline="2026-12-10")
    assert update.await_args.kwargs["obj_in"].deadline == datetime(
        2026, 12, 10, 23, 59, 59, tzinfo=ZoneInfo(VN)
    )
    assert "OK: updated task" in out
    assert "deadline: 2026-12-10" in out


@pytest.mark.asyncio
async def test_the_deadline_follows_the_users_time_zone(allowed):  # noqa: F811
    task = _task()
    _, update = await _update(task, tz="America/New_York", deadline="2026-12-10")
    deadline = update.await_args.kwargs["obj_in"].deadline
    assert deadline.astimezone(UTC) == datetime(2026, 12, 11, 4, 59, 59, tzinfo=UTC)


@pytest.mark.asyncio
async def test_a_deadline_can_be_removed(allowed):  # noqa: F811
    task = _task()
    out, update = await _update(task, deadline="none")
    assert update.await_args.kwargs["obj_in"].model_dump(exclude_unset=True) == {
        "deadline": None
    }
    assert "deadline: none" in out


@pytest.mark.asyncio
async def test_an_unreadable_deadline_is_refused(allowed):  # noqa: F811
    task = _task()
    out, update = await _update(task, deadline="tuần sau")
    assert out.startswith("FAILED: deadline must be a date")
    update.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_update_that_changes_nothing_says_so(allowed):  # noqa: F811
    # the case from the chat: priority high re-sent for a task that is high
    task = _task()
    out, update = await _update(task, priority="high", status="todo")
    update.assert_not_awaited()
    assert out.startswith("OK: nothing changed")
    assert "do not say you updated it" in out
    assert "deadline: 2026-01-01" in out  # the user's date, with the year


@pytest.mark.asyncio
async def test_create_task_with_a_deadline(allowed):  # noqa: F811
    user = SimpleNamespace(id=uuid.uuid4(), full_name="Thien")
    db = _db()
    db.scalar.return_value = None  # no duplicate
    created = _task(title="Viết test", priority="medium", deadline=None)
    create = AsyncMock(return_value=created)

    async def fill(db, task_in, creator_id):
        created.deadline = task_in.deadline
        return created

    create.side_effect = fill
    with (
        patch.object(task_manager, "create_task", create),
        patch.object(automation_manager, "execute_rules", AsyncMock()),
        patch.object(task_events, "emit", AsyncMock()),
    ):
        out = await tools.dispatch_tool_call(
            _call("create_task", title="Viết test", deadline="2026-12-24"),
            created.project_id,
            user,
            db,
            features=TEAM,
            tz=VN,
        )
    assert create.await_args.args[1].deadline == datetime(
        2026, 12, 24, 23, 59, 59, tzinfo=ZoneInfo(VN)
    )
    assert "deadline 2026-12-24" in out


def test_deadline_is_offered_on_create_and_update():
    offered = {t["function"]["name"]: t for t in tools.tools_for(TEAM, "kanban")}
    for name in ("create_task", "update_task"):
        assert "deadline" in offered[name]["function"]["parameters"]["properties"]


def test_foreign_script_is_dropped_from_text():
    assert (
        llm.drop_foreign_script("gợi ý một deadline合理 dựa trên")
        == "gợi ý một deadline dựa trên"
    )
    assert llm.drop_foreign_script("") == ""


@pytest.mark.asyncio
async def test_a_chat_reply_never_shows_chinese_words():
    out, *_ = await _run_chat(
        [
            [
                _chunk("Tôi gợi ý một deadline合理 "),
                _chunk("là 10/12.", finish_reason="stop"),
            ]
        ]
    )
    assert "合理" not in out
    assert "deadline là 10/12." in out or "deadline  là 10/12." in out
