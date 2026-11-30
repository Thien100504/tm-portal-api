"""What each automation action does to a task."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.automation import actions as a


def _task(**kw):
    base = dict(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        sprint_id=None,
        assignee_id=None,
        title="Viết API",
        description=None,
        priority="medium",
        status="todo",
        deadline=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


RULE = SimpleNamespace(id=uuid.uuid4(), name="Quy tắc", created_by=uuid.uuid4())


@pytest.mark.asyncio
async def test_set_priority():
    t = _task()
    assert (
        await a.SetPriorityAction().execute(MagicMock(), RULE, t, "high") is True
        and t.priority == "high"
    )
    assert (
        await a.SetPriorityAction().execute(MagicMock(), RULE, t, "high") is False
    )  # unchanged
    assert await a.SetPriorityAction().execute(MagicMock(), RULE, t, "urgent") is False


@pytest.mark.asyncio
async def test_assign_to_sprint_only_a_live_sprint_of_the_same_project():
    t = _task()
    sprint = SimpleNamespace(project_id=t.project_id, is_deleted=False)
    db = MagicMock(get=AsyncMock(return_value=sprint))
    sid = uuid.uuid4()
    assert (
        await a.AssignToSprintAction().execute(db, RULE, t, str(sid)) is True
        and t.sprint_id == sid
    )
    other = SimpleNamespace(project_id=uuid.uuid4(), is_deleted=False)
    t2 = _task()
    assert (
        await a.AssignToSprintAction().execute(
            MagicMock(get=AsyncMock(return_value=other)), RULE, t2, str(sid)
        )
        is False
    )
    assert (
        await a.AssignToSprintAction().execute(db, RULE, _task(), "not-a-uuid") is False
    )
    assert await a.AssignToSprintAction().execute(db, RULE, _task(), None) is False


@pytest.mark.asyncio
async def test_remove_from_sprint_and_set_deadline():
    t = _task(sprint_id=uuid.uuid4())
    assert (
        await a.RemoveFromSprintAction().execute(MagicMock(), RULE, t, None) is True
        and t.sprint_id is None
    )
    assert await a.RemoveFromSprintAction().execute(MagicMock(), RULE, t, None) is False
    assert await a.SetDeadlineAction().execute(MagicMock(), RULE, t, "3") is True
    assert abs((t.deadline - datetime.now(UTC)) - timedelta(days=3)) < timedelta(
        seconds=5
    )
    assert await a.SetDeadlineAction().execute(MagicMock(), RULE, t, "soon") is False


@pytest.mark.asyncio
async def test_reassign_only_to_a_project_member_and_notifies():
    uid = uuid.uuid4()
    t = _task()
    push = AsyncMock()
    with patch("app.modules.notifications.service.create_and_push", push):
        assert (
            await a.ReassignAction().execute(
                MagicMock(scalar=AsyncMock(return_value=None)), RULE, t, str(uid)
            )
            is False
        )
        assert t.assignee_id is None
        assert (
            await a.ReassignAction().execute(
                MagicMock(scalar=AsyncMock(return_value=uid)), RULE, t, str(uid)
            )
            is True
        )
    assert t.assignee_id == uid
    assert push.await_args.kwargs["user_id"] == uid and push.await_args.kwargs[
        "message_params"
    ] == {"rule": "Quy tắc"}
    assert (
        await a.ReassignAction().execute(MagicMock(), RULE, t, str(uid)) is False
    )  # already assigned


@pytest.mark.asyncio
async def test_add_comment_as_the_rule_author():
    db = MagicMock()
    assert await a.AddCommentAction().execute(db, RULE, _task(), "Đã xong") is True
    comment = db.add.call_args.args[0]
    assert comment.content == "Đã xong" and comment.user_id == RULE.created_by
    assert await a.AddCommentAction().execute(db, RULE, _task(), "") is False


@pytest.mark.asyncio
async def test_custom_notification_goes_to_the_assignee():
    push = AsyncMock()
    t = _task(assignee_id=uuid.uuid4())
    with patch("app.modules.notifications.service.create_and_push", push):
        assert (
            await a.SendCustomNotificationAction().execute(
                MagicMock(), RULE, t, "Nhớ review"
            )
            is True
        )
        assert (
            await a.SendCustomNotificationAction().execute(
                MagicMock(), RULE, _task(), "x"
            )
            is False
        )  # nobody assigned
    assert push.await_args.kwargs["user_id"] == t.assignee_id
    with patch(
        "app.modules.notifications.service.create_and_push",
        AsyncMock(side_effect=RuntimeError("down")),
    ):
        assert (
            await a.SendCustomNotificationAction().execute(MagicMock(), RULE, t, "x")
            is False
        )


@pytest.mark.asyncio
async def test_ai_actions_hand_the_task_to_the_ai_worker():
    sent = []
    with patch.object(
        a, "publish_reliably", lambda key, payload: sent.append((key, payload)) or True
    ):
        assert (
            await a.AIGenerateSubtasksAction().execute(MagicMock(), RULE, _task(), None)
            is True
        )
        assert (
            await a.AIAutoEstimateAction().execute(MagicMock(), RULE, _task(), None)
            is True
        )
    assert [k for k, _ in sent] == ["task.ai.breakdown", "task.ai.estimate"]
    assert sent[0][1]["actor_id"] == str(RULE.created_by)


@pytest.mark.asyncio
async def test_execute_action_dispatch():
    t = _task()
    rule = SimpleNamespace(
        actions={"type": "set_priority", "value": "low"},
        name="r",
        id=1,
        created_by=None,
    )
    assert await a.execute_action(MagicMock(), rule, t) is True and t.priority == "low"
    rule.actions = {"type": "launch"}
    assert await a.execute_action(MagicMock(), rule, t) is False
    assert set(a.ACTION_REGISTRY) == {
        "set_status",
        "set_priority",
        "assign_to_sprint",
        "remove_from_sprint",
        "set_deadline",
        "reassign",
        "add_comment",
        "send_custom_notification",
        "ai_generate_subtasks",
        "ai_auto_estimate",
    }
