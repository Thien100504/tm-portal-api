"""Event delivery (publisher confirms + outbox), automation guards, chat limits,
WebSocket re-checks, Telegram group de-duplication, audit retention, stale
lookback, workspace role listing."""

import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from pika.exceptions import AMQPConnectionError, UnroutableError
from pydantic import ValidationError

import app.events.publisher as publisher


class FakeRedis:
    def __init__(self):
        self.lists = {}

    def rpush(self, k, v):
        self.lists.setdefault(k, []).append(v)

    def lpush(self, k, v):
        self.lists.setdefault(k, []).insert(0, v)

    def lpop(self, k):
        lst = self.lists.get(k) or []
        return lst.pop(0) if lst else None

    def llen(self, k):
        return len(self.lists.get(k, []))

    def ltrim(self, k, start, end):
        self.lists[k] = (
            self.lists.get(k, [])[start:]
            if end == -1
            else self.lists[k][start : end + 1]
        )


def _publisher_cm(pub):
    cm = MagicMock()
    cm.__enter__ = MagicMock(return_value=pub)
    cm.__exit__ = MagicMock(return_value=False)
    return cm


# ── 1. publisher confirms + outbox ──────────────────────────────────────


def test_publish_reliably_success():
    pub = MagicMock()
    with patch.object(publisher, "EventPublisher", return_value=pub):
        assert publisher.publish_reliably("task.created", {"a": 1}) is True
    pub.publish.assert_called_once_with("task.created", {"a": 1})


def test_unroutable_event_goes_to_the_outbox_without_retrying():
    pub = MagicMock()
    pub.publish.side_effect = UnroutableError([])
    r = FakeRedis()
    with (
        patch.object(publisher, "EventPublisher", return_value=pub),
        patch.object(publisher, "_redis", return_value=r),
    ):
        assert publisher.publish_reliably("task.created", {"a": 1}) is False
    assert pub.publish.call_count == 1
    item = json.loads(r.lists[publisher.OUTBOX_KEY][0])
    assert item["routing_key"] == "task.created" and item["reason"] == "no queue bound"


def test_broker_down_retries_then_keeps_the_event():
    r = FakeRedis()
    with (
        patch.object(
            publisher, "EventPublisher", side_effect=AMQPConnectionError("down")
        ) as ep,
        patch.object(publisher, "_redis", return_value=r),
    ):
        assert publisher.publish_reliably("sprint.started", {"s": 1}) is False
    assert ep.call_count == publisher.PUBLISH_ATTEMPTS
    assert r.llen(publisher.OUTBOX_KEY) == 1


def test_lost_only_when_redis_fails_too():
    with (
        patch.object(
            publisher, "EventPublisher", side_effect=AMQPConnectionError("down")
        ),
        patch.object(publisher, "_redis", side_effect=ConnectionError("redis down")),
    ):
        assert (
            publisher.publish_reliably("task.created", {}) is False
        )  # logged, no exception


def test_flush_outbox_publishes_in_order_and_stops_at_a_failure():
    r = FakeRedis()
    for i in range(3):
        r.rpush(
            publisher.OUTBOX_KEY,
            json.dumps({"routing_key": f"task.e{i}", "payload": {"i": i}}),
        )
    pub = MagicMock()
    pub.publish.side_effect = [None, AMQPConnectionError("down")]
    with (
        patch.object(publisher, "EventPublisher", return_value=_publisher_cm(pub)),
        patch.object(publisher, "_redis", return_value=r),
    ):
        assert publisher.flush_outbox() == 1
    left = [json.loads(x)["routing_key"] for x in r.lists[publisher.OUTBOX_KEY]]
    assert left == ["task.e1", "task.e2"]  # the failed one went back to the front


def test_flush_outbox_empty_is_a_no_op():
    with (
        patch.object(publisher, "_redis", return_value=FakeRedis()),
        patch.object(publisher, "EventPublisher") as ep,
    ):
        assert publisher.flush_outbox() == 0
    ep.assert_not_called()


def test_channel_uses_confirms_and_mandatory():
    channel = MagicMock()
    conn = MagicMock(is_open=True)
    conn.channel.return_value = channel
    with patch.object(publisher.pika, "BlockingConnection", return_value=conn):
        p = publisher.EventPublisher()
        p.publish("task.created", {})
    channel.confirm_delivery.assert_called_once()
    assert channel.basic_publish.call_args.kwargs["mandatory"] is True


# ── 2. at most 10 active rules, whatever the path ──────────────────────


def _db_with_active(count):
    db = MagicMock()
    res = MagicMock()
    res.scalar_one.return_value = count
    res.scalars.return_value.all.return_value = []
    db.execute = AsyncMock(return_value=res)
    db.flush, db.refresh = AsyncMock(), AsyncMock()
    return db


@pytest.mark.asyncio
async def test_toggle_on_at_the_limit_is_refused():
    from app.modules.automation.manager import automation_manager

    rule = SimpleNamespace(is_active=False, project_id=uuid.uuid4())
    with pytest.raises(HTTPException) as e:
        await automation_manager.toggle(_db_with_active(10), rule)
    assert (
        e.value.detail == "automation.rule_limit_exceeded" and rule.is_active is False
    )


@pytest.mark.asyncio
async def test_toggle_off_at_the_limit_is_allowed():
    from app.modules.automation.manager import automation_manager

    rule = SimpleNamespace(is_active=True, project_id=uuid.uuid4())
    await automation_manager.toggle(_db_with_active(10), rule)
    assert rule.is_active is False


@pytest.mark.asyncio
async def test_update_to_active_at_the_limit_is_refused():
    from app.modules.automation.manager import automation_manager
    from app.modules.automation.schemas import AutomationRuleUpdate

    rule = SimpleNamespace(
        is_active=False,
        project_id=uuid.uuid4(),
        id=uuid.uuid4(),
        name="r",
        conditions=None,
        actions={"type": "set_priority", "value": "high"},
        trigger_event="task.created",
    )
    with pytest.raises(HTTPException):
        await automation_manager.update(
            _db_with_active(10), rule, AutomationRuleUpdate(is_active=True)
        )


@pytest.mark.asyncio
async def test_create_inactive_rule_at_the_limit_is_allowed():
    from app.modules.automation.manager import automation_manager
    from app.modules.automation.schemas import AutomationRuleCreate

    db = _db_with_active(10)
    db.add = MagicMock()
    data = AutomationRuleCreate(
        name="x",
        trigger_event="task.created",
        actions={"type": "set_priority", "value": "high"},
        is_active=False,
    )
    await automation_manager.create(db, uuid.uuid4(), data, uuid.uuid4())
    db.add.assert_called_once()


# ── 3. action values checked when saved; set_status obeys the board rules ──


@pytest.mark.parametrize(
    "actions",
    [
        {"type": "set_status", "value": "finished"},
        {"type": "set_priority", "value": "urgent"},
        {"type": "reassign", "value": "not-a-uuid"},
        {"type": "assign_to_sprint", "value": None},
        {"type": "set_deadline", "value": "soon"},
        {"type": "set_deadline", "value": 9999},
        {"type": "add_comment", "value": "   "},
        {"type": "send_custom_notification", "value": "x" * 2001},
        {"type": "fly"},
    ],
)
def test_invalid_action_values(actions):
    from app.modules.automation.schemas import validate_action

    with pytest.raises(HTTPException):
        validate_action(actions)


@pytest.mark.parametrize(
    "actions",
    [
        {"type": "set_status", "value": "done"},
        {"type": "set_priority", "value": "low"},
        {"type": "reassign", "value": str(uuid.uuid4())},
        {"type": "set_deadline", "value": "3"},
        {"type": "add_comment", "value": "Xong"},
        {"type": "remove_from_sprint"},
        {"type": "ai_auto_estimate"},
    ],
)
def test_valid_action_values(actions):
    from app.modules.automation.schemas import validate_action

    validate_action(actions)


@pytest.mark.asyncio
async def test_set_status_rule_cannot_skip_open_subtasks():
    from app.modules.automation.actions import SetStatusAction

    task = SimpleNamespace(status="in_progress", id=uuid.uuid4())
    rule = SimpleNamespace(id=uuid.uuid4())
    refused = AsyncMock(side_effect=HTTPException(400, "task.error_subtasks_not_done"))
    with patch("app.modules.tasks.manager.task_manager.update_status", refused):
        assert await SetStatusAction().execute(MagicMock(), rule, task, "done") is False
    assert task.status == "in_progress"


@pytest.mark.asyncio
async def test_set_status_rule_goes_through_update_status():
    from app.modules.automation.actions import SetStatusAction

    task = SimpleNamespace(status="todo", id=uuid.uuid4())
    ok = AsyncMock()
    with patch("app.modules.tasks.manager.task_manager.update_status", ok):
        assert (
            await SetStatusAction().execute(
                MagicMock(), SimpleNamespace(id=1), task, "in_progress"
            )
            is True
        )
    ok.assert_awaited_once()


# ── 4. chat limits ─────────────────────────────────────────────────────


def test_chat_message_length_is_limited():
    from app.modules.ai.schemas import ChatMessageInput

    ChatMessageInput(content="x" * 4000)
    with pytest.raises(ValidationError):
        ChatMessageInput(content="x" * 4001)
    with pytest.raises(ValidationError):
        ChatMessageInput(content="")


@pytest.mark.asyncio
async def test_chat_rate_limit():
    from app.modules.ai import limits

    counts = {}

    class R:
        async def incr(self, k):
            counts[k] = counts.get(k, 0) + 1
            return counts[k]

        async def expire(self, k, s):
            pass

        async def aclose(self):
            pass

    user = SimpleNamespace(id=uuid.uuid4())
    settings = SimpleNamespace(REDIS_URL="redis://x", AI_CHAT_PER_MINUTE=3)
    with (
        patch.object(limits, "redis_client", return_value=R()),
        patch.object(limits, "get_settings", return_value=settings),
    ):
        for _ in range(3):
            await limits.chat_rate_limit(user)
        with pytest.raises(HTTPException) as e:
            await limits.chat_rate_limit(user)
    assert e.value.status_code == 429


@pytest.mark.asyncio
async def test_chat_rate_limit_lets_messages_through_when_redis_is_down():
    from app.modules.ai import limits

    with patch.object(limits, "redis_client", side_effect=ConnectionError("down")):
        await limits.chat_rate_limit(SimpleNamespace(id=uuid.uuid4()))


def test_stream_routes_have_the_rate_limit():
    from app.modules.ai import chat_router, router
    from app.modules.ai.limits import chat_rate_limit

    routes = [
        r
        for m in (router, chat_router)
        for r in m.router.routes
        if getattr(r, "path", "").endswith("/stream")
    ]
    assert len(routes) == 2
    for r in routes:
        assert any(dep.call is chat_rate_limit for dep in r.dependant.dependencies)


# ── 5. WebSocket checked again while open ──────────────────────────────


@pytest.mark.asyncio
async def test_open_socket_is_closed_when_no_longer_allowed():
    from app.modules.websocket import router as ws

    sock = MagicMock()
    sock.receive_text = AsyncMock(return_value="ping")
    sock.send_text, sock.close = AsyncMock(), AsyncMock()
    with (
        patch.object(ws, "RECHECK_SECONDS", 0),
        patch.object(ws, "_still_allowed", AsyncMock(return_value=False)),
    ):
        await ws._serve(sock, "tok", None)
    sock.close.assert_awaited_once()
    assert sock.close.await_args.kwargs["code"] == 1008
    sock.send_text.assert_not_called()


@pytest.mark.asyncio
async def test_still_allowed_checks_project_membership():
    from app.modules.websocket import router as ws

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=MagicMock())
    session.__aexit__ = AsyncMock(return_value=False)
    user = SimpleNamespace(id=uuid.uuid4())
    with (
        patch.object(ws, "AsyncSessionLocal", return_value=session),
        patch.object(ws, "get_current_user_from_token", AsyncMock(return_value=user)),
        patch.object(
            ws.project_manager, "get_project_for_user", AsyncMock(return_value=None)
        ),
    ):
        assert await ws._still_allowed("tok", uuid.uuid4()) is False
    with (
        patch.object(ws, "AsyncSessionLocal", return_value=session),
        patch.object(
            ws, "get_current_user_from_token", AsyncMock(side_effect=HTTPException(401))
        ),
    ):
        assert await ws._still_allowed("tok", None) is False


@pytest.mark.asyncio
async def test_websocket_token_from_before_a_password_change_is_refused():
    from app.modules.auth import dependencies as deps

    uid = uuid.uuid4()
    user = SimpleNamespace(
        id=uid, is_active=True, password_changed_at=datetime.now(UTC)
    )
    payload = {
        "type": "access",
        "sub": str(uid),
        "iat": (datetime.now(UTC) - timedelta(hours=1)).timestamp(),
    }
    db = MagicMock(get=AsyncMock(return_value=user))
    with (
        patch.object(deps, "decode_token", return_value=payload),
        patch.object(deps, "is_token_blacklisted", AsyncMock(return_value=False)),
    ):
        with pytest.raises(HTTPException):
            await deps.get_current_user_from_token("tok", db)
        payload["iat"] = time.time() + 5
        assert await deps.get_current_user_from_token("tok", db) is user


# ── 7. one Telegram message per project group ──────────────────────────


@pytest.mark.asyncio
async def test_group_chat_gets_one_message_per_event():
    from app.events import task_events

    users = {
        uuid.uuid4(): SimpleNamespace(id=None, email="a@x", telegram_chat_id=None)
        for _ in range(3)
    }
    for k, u in users.items():
        u.id = k
    project = SimpleNamespace(telegram_chat_id="-100123")

    async def get(model, key):
        return project if model.__name__ == "Project" else users.get(key)

    member = MagicMock()
    member.telegram_thread_id = None
    res = MagicMock()
    res.scalars.return_value.first.return_value = member
    db = MagicMock(get=get, execute=AsyncMock(return_value=res))
    ctx = SimpleNamespace(
        db=db,
        task=SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4()),
        stakeholders=list(users),
        meta={"title_key": "k"},
        event_type="task.updated",
        background_tasks=MagicMock(),
    )
    await task_events.RabbitMQHandler().handle(ctx)
    payloads = [c.args[2] for c in ctx.background_tasks.add_task.call_args_list]
    assert len(payloads) == 3
    assert sum("telegram_chat_id" in p for p in payloads) == 1


# ── 8. audit retention ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_purge_old_executions():
    from app.events.pipeline import purge_old_executions

    db = MagicMock(commit=AsyncMock())
    db.execute = AsyncMock(return_value=SimpleNamespace(rowcount=7))
    assert await purge_old_executions(db, 30) == 7
    sql = str(db.execute.await_args.args[0])
    assert "DELETE FROM pipeline_executions" in sql and "created_at <" in sql


# ── 9. stale has a lookback like overdue ───────────────────────────────


def test_stale_query_has_a_lower_bound():
    from app.modules.automation import time_triggers

    query, _ = time_triggers._candidates(datetime.now(UTC))["task.stale"]
    sql = str(query)
    assert sql.count("tasks.updated_at") >= 2 and "tasks.updated_at >" in sql


# ── 10. a workspace's roles only for its people ────────────────────────


@pytest.mark.asyncio
async def test_roles_of_another_workspace_are_refused():
    from app.modules.rbac import router as rbac_router

    with patch.object(
        rbac_router.rbac_manager, "can_see_workspace", AsyncMock(return_value=False)
    ):
        with pytest.raises(HTTPException) as e:
            await rbac_router.get_roles(
                scope="workspace",
                workspace_id=uuid.uuid4(),
                db=MagicMock(),
                current_user=SimpleNamespace(id=1),
            )
    assert e.value.status_code == 403


@pytest.mark.asyncio
async def test_can_see_workspace():
    from app.modules.rbac.manager import rbac_manager

    owner, member, stranger = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    ws = SimpleNamespace(owner_id=owner)

    def db_for(member_row):
        db = MagicMock()
        db.scalar = AsyncMock(side_effect=[ws, member_row])
        return db

    wid = uuid.uuid4()
    assert await rbac_manager.can_see_workspace(
        db_for(None), SimpleNamespace(id=owner, system_role="user"), wid
    )
    assert await rbac_manager.can_see_workspace(
        db_for(member), SimpleNamespace(id=member, system_role="user"), wid
    )
    assert not await rbac_manager.can_see_workspace(
        db_for(None), SimpleNamespace(id=stranger, system_role="user"), wid
    )
    assert await rbac_manager.can_see_workspace(
        MagicMock(), SimpleNamespace(id=stranger, system_role="admin"), wid
    )


# ── self-service password change ──


@pytest.mark.asyncio
async def test_password_change_needs_the_current_password_and_ends_sessions():
    from app.modules.auth.schemas import UserUpdate
    from app.modules.auth.security import get_password_hash
    from app.modules.users import router as users_router

    user = SimpleNamespace(
        id=uuid.uuid4(), password_hash=get_password_hash("OldPass123")
    )
    with pytest.raises(HTTPException) as e:
        await users_router.update_users_me(
            UserUpdate(password="NewPass123"), MagicMock(), user
        )
    assert e.value.detail == "auth.current_password_invalid"
    with pytest.raises(HTTPException):
        await users_router.update_users_me(
            UserUpdate(password="NewPass123", current_password="wrong"),
            MagicMock(),
            user,
        )
    upd = AsyncMock(return_value=user)
    with patch.object(users_router.user_manager, "update", upd):
        await users_router.update_users_me(
            UserUpdate(password="NewPass123", current_password="OldPass123"),
            MagicMock(),
            user,
        )
    upd.assert_awaited_once()


@pytest.mark.asyncio
async def test_google_only_account_sets_a_first_password_without_one():
    from app.modules.auth.schemas import UserUpdate
    from app.modules.users import router as users_router

    user = SimpleNamespace(id=uuid.uuid4(), password_hash=None)
    upd = AsyncMock(return_value=user)
    with patch.object(users_router.user_manager, "update", upd):
        await users_router.update_users_me(
            UserUpdate(password="NewPass123"), MagicMock(), user
        )
    upd.assert_awaited_once()


@pytest.mark.asyncio
async def test_password_change_stamps_password_changed_at():
    from app.modules.auth.manager import user_manager

    captured = {}

    async def base_update(self, db, *, db_obj, obj_in):
        captured.update(obj_in)
        return db_obj

    with patch("app.core.base_manager.BaseManager.update", base_update):
        await user_manager.update(
            MagicMock(),
            db_obj=SimpleNamespace(),
            obj_in={"password": "NewPass123", "current_password": "x"},
        )
    assert (
        "password_changed_at" in captured
        and "current_password" not in captured
        and "password" not in captured
    )


def test_token_from_the_same_second_as_a_password_change():
    """iat is kept to the microsecond: a token issued 0.3 s before the change is
    refused, one issued 0.3 s after it is not (int seconds let the first pass)."""
    from app.modules.auth.dependencies import issued_before_password_change

    changed = datetime(2026, 11, 30, 12, 0, 0, 500_000, tzinfo=UTC)
    user = SimpleNamespace(password_changed_at=changed)
    assert (
        issued_before_password_change({"iat": changed.timestamp() - 0.3}, user) is True
    )
    assert (
        issued_before_password_change({"iat": changed.timestamp() + 0.3}, user) is False
    )


def test_tokens_with_a_precise_iat_decode():
    from app.modules.auth.security import create_access_token, decode_token

    payload = decode_token(create_access_token(subject=str(uuid.uuid4())))
    assert payload and isinstance(payload["iat"], float)


def test_publisher_connection_is_reused_and_reopened_after_a_failure():
    pubs = [MagicMock(), MagicMock()]
    pubs[0]._connection.is_open = True
    with patch.object(publisher, "EventPublisher", side_effect=pubs) as ep:
        assert publisher.publish_reliably("task.created", {"n": 1})
        assert publisher.publish_reliably("task.created", {"n": 2})
        assert ep.call_count == 1  # one connection for both events
        pubs[0].publish.side_effect = AMQPConnectionError("lost")
        assert publisher.publish_reliably("task.created", {"n": 3})
    assert ep.call_count == 2  # dropped and reopened
    pubs[0].close.assert_called_once()
    pubs[1].publish.assert_called_once_with("task.created", {"n": 3})


# ── shared Redis pool ──


@pytest.mark.asyncio
async def test_redis_client_shares_one_pool_per_loop():
    from app.core import redis as core_redis

    a, b = core_redis.redis_client(), core_redis.redis_client()
    assert a.connection_pool is b.connection_pool  # no new connection per request
    assert core_redis.redis_client(decode=True).connection_pool is not a.connection_pool


@pytest.mark.asyncio
async def test_task_soft_delete_takes_subtasks_and_links():
    from app.modules.tasks.manager import task_manager

    task = SimpleNamespace(
        id=uuid.uuid4(), is_deleted=False, deleted_at=None, deleted_by=None
    )
    res = MagicMock()
    res.scalars.return_value.all.return_value = [uuid.uuid4()]
    db = MagicMock(execute=AsyncMock(return_value=res), flush=AsyncMock())
    uid = uuid.uuid4()
    await task_manager.soft_delete(db, task, uid)
    sqls = [str(c.args[0]) for c in db.execute.await_args_list]
    assert any("DELETE FROM task_dependencies" in q for q in sqls)
    assert any("UPDATE tasks" in q for q in sqls)
    assert task.is_deleted and task.deleted_by == uid
