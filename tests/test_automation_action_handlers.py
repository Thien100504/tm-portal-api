"""What each automation action does to a task."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.automation import actions as a


@pytest.fixture(autouse=True)
def _everyone_still_in_the_project():
    """The fake db has no members table: everyone named is still in the project
    (leaving is covered against Postgres in test_former_members_pg.py)."""

    async def still_in(_db, _project_id, user_ids):
        return {u for u in user_ids if u}

    with patch(
        "app.modules.projects.membership.active_member_ids", side_effect=still_in
    ):
        yield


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
        created_by=None,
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


def _notify_rule(recipients=None):
    actions = {"type": "send_custom_notification", "value": "x"}
    if recipients is not None:
        actions["recipients"] = recipients
    return SimpleNamespace(id=uuid.uuid4(), name="Quy tắc", actions=actions)


def _db_with_managers(owner, members):
    db = MagicMock()
    db.scalar = AsyncMock(return_value=owner)
    result = MagicMock()
    result.scalars.return_value.all.return_value = members
    db.execute = AsyncMock(return_value=result)
    return db


@pytest.mark.asyncio
async def test_custom_notification_goes_to_the_assignee():
    push = AsyncMock()
    t = _task(assignee_id=uuid.uuid4())
    rule = _notify_rule()  # saved before recipients existed
    with patch("app.modules.notifications.service.create_and_push", push):
        assert (
            await a.SendCustomNotificationAction().execute(
                MagicMock(), rule, t, "Nhớ review"
            )
            is True
        )
        assert (
            await a.SendCustomNotificationAction().execute(
                MagicMock(), rule, _task(), "x"
            )
            is False
        )  # nobody assigned
    assert push.await_args.kwargs["user_id"] == t.assignee_id
    with patch(
        "app.modules.notifications.service.create_and_push",
        AsyncMock(side_effect=RuntimeError("down")),
    ):
        assert (
            await a.SendCustomNotificationAction().execute(MagicMock(), rule, t, "x")
            is False
        )


@pytest.mark.asyncio
async def test_overdue_rule_can_notify_the_project_managers_once_each():
    owner, pm, assignee = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    # the owner is also a PM member: notified once
    db = _db_with_managers(owner, [pm, owner])
    t = _task(assignee_id=assignee)
    push = AsyncMock()
    with patch("app.modules.notifications.service.create_and_push", push):
        assert await a.SendCustomNotificationAction().execute(
            db, _notify_rule(["assignee", "managers"]), t, "Task quá hạn"
        )
    assert [c.kwargs["user_id"] for c in push.await_args_list] == [assignee, owner, pm]


@pytest.mark.asyncio
async def test_an_unassigned_task_still_reaches_its_creator():
    creator = uuid.uuid4()
    push = AsyncMock()
    with patch("app.modules.notifications.service.create_and_push", push):
        assert await a.SendCustomNotificationAction().execute(
            MagicMock(),
            _notify_rule(["assignee", "creator"]),
            _task(created_by=creator),
            "x",
        )
    assert push.await_args.kwargs["user_id"] == creator


@pytest.mark.asyncio
async def test_one_failed_recipient_does_not_stop_the_others():
    owner, pm = uuid.uuid4(), uuid.uuid4()
    push = AsyncMock(side_effect=[RuntimeError("down"), None])
    with patch("app.modules.notifications.service.create_and_push", push):
        assert await a.SendCustomNotificationAction().execute(
            _db_with_managers(owner, [pm]), _notify_rule(["managers"]), _task(), "x"
        )
    assert push.await_count == 2


@pytest.mark.parametrize("recipients", [[], ["boss"], "managers", ["assignee", None]])
def test_invalid_recipients_are_refused_when_the_rule_is_saved(recipients):
    from fastapi import HTTPException

    from app.modules.automation.schemas import validate_action

    with pytest.raises(HTTPException):
        validate_action(
            {"type": "send_custom_notification", "value": "x", "recipients": recipients}
        )
    validate_action(
        {"type": "send_custom_notification", "value": "x", "recipients": ["managers"]}
    )


@pytest.mark.asyncio
async def test_ai_actions_hand_the_task_to_the_ai_worker(outbox_events):
    assert (
        await a.AIGenerateSubtasksAction().execute(MagicMock(), RULE, _task(), None)
        is True
    )
    assert (
        await a.AIAutoEstimateAction().execute(MagicMock(), RULE, _task(), None) is True
    )
    # queued in the rule's transaction (outbox), published after the commit
    assert [k for k, _ in outbox_events] == ["task.ai.breakdown", "task.ai.estimate"]
    assert outbox_events[0][1]["actor_id"] == str(RULE.created_by)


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
