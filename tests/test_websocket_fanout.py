"""WebSocket fan-out: the connection manager and the Redis listener that feeds it."""

import asyncio
import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.websocket import listener as listener_mod
from app.modules.websocket import manager as manager_mod
from app.modules.websocket.manager import ConnectionManager


def _ws(fail=False):
    ws = MagicMock()
    ws.accept = AsyncMock()
    ws.send_json = AsyncMock(side_effect=RuntimeError("gone") if fail else None)
    return ws


@pytest.mark.asyncio
async def test_connect_and_disconnect_keep_the_maps_clean():
    m = ConnectionManager()
    pid = uuid.uuid4()
    ws = _ws()
    await m.connect(ws, project_id=pid, user_id="u1")
    ws.accept.assert_awaited_once()
    assert m.active_connections[pid] == [ws] and m.user_connections["u1"] == [ws]
    m.disconnect(ws, pid)  # user resolved from the reverse map
    assert (
        pid not in m.active_connections
        and "u1" not in m.user_connections
        and not m._ws_user
    )


@pytest.mark.asyncio
async def test_already_accepted_socket_is_not_accepted_twice():
    m = ConnectionManager()
    ws = _ws()
    await m.connect(ws, user_id="u1", accepted=True)
    ws.accept.assert_not_awaited()


@pytest.mark.asyncio
async def test_broadcast_drops_dead_sockets():
    m = ConnectionManager()
    pid = uuid.uuid4()
    alive, dead = _ws(), _ws(fail=True)
    await m.connect(alive, project_id=pid, user_id="a")
    await m.connect(dead, project_id=pid, user_id="b")
    await m._local_broadcast_to_project(pid, {"action": "invalidate"})
    alive.send_json.assert_awaited_once_with({"action": "invalidate"})
    assert m.active_connections[pid] == [alive] and "b" not in m.user_connections


@pytest.mark.asyncio
async def test_send_to_user_reaches_every_tab_and_drops_dead_ones():
    m = ConnectionManager()
    tab1, tab2 = _ws(), _ws(fail=True)
    await m.connect(tab1, user_id="u1")
    await m.connect(tab2, user_id="u1")
    await m._local_send_to_user("u1", {"action": "notification"})
    tab1.send_json.assert_awaited_once()
    assert m.user_connections["u1"] == [tab1]


@pytest.mark.asyncio
async def test_broadcast_goes_through_redis_and_falls_back_to_local():
    m = ConnectionManager()
    pid = uuid.uuid4()
    ws = _ws()
    await m.connect(ws, project_id=pid)
    pool = MagicMock(publish=AsyncMock())
    with patch.object(manager_mod, "_redis_pool", pool):
        await m.broadcast_to_project(pid, {"x": 1})
    pool.publish.assert_awaited_once_with(f"ws:projects:{pid}", json.dumps({"x": 1}))
    ws.send_json.assert_not_awaited()  # every API process gets it from Redis instead
    pool.publish.side_effect = ConnectionError("down")
    with patch.object(manager_mod, "_redis_pool", pool):
        await m.broadcast_to_project(pid, {"x": 2})
    ws.send_json.assert_awaited_once_with({"x": 2})


@pytest.mark.asyncio
async def test_pool_lifecycle():
    with patch.object(
        manager_mod.aioredis, "from_url", return_value=MagicMock(aclose=AsyncMock())
    ) as fu:
        manager_mod.init_redis_pool("redis://x")
        assert manager_mod._redis_pool is not None
        await manager_mod.close_redis_pool()
    assert (
        manager_mod._redis_pool is None and fu.call_args.kwargs["max_connections"] == 20
    )


class FakePubSub:
    def __init__(self, messages):
        self.messages = messages

    async def psubscribe(self, *patterns):
        self.patterns = patterns

    async def listen(self):
        for m in self.messages:
            yield m
        raise asyncio.CancelledError  # the app shutting down


@pytest.mark.asyncio
async def test_listener_routes_board_and_personal_messages():
    pid = uuid.uuid4()
    msgs = [
        {"type": "psubscribe"},
        {
            "type": "pmessage",
            "channel": f"ws:projects:{pid}",
            "data": json.dumps({"action": "invalidate"}),
        },
        {
            "type": "pmessage",
            "channel": "notifications:u1",
            "data": json.dumps({"title": "Hi"}),
        },
        {"type": "pmessage", "channel": "ws:projects:not-a-uuid", "data": "{}"},
        {"type": "pmessage", "channel": "notifications:u1", "data": "{broken"},
    ]
    client = MagicMock()
    client.pubsub.return_value = FakePubSub(msgs)
    fake_manager = MagicMock(
        _local_broadcast_to_project=AsyncMock(), _local_send_to_user=AsyncMock()
    )
    with (
        patch.object(listener_mod.aioredis, "from_url", return_value=client),
        patch.object(manager_mod, "manager", fake_manager),
    ):
        await listener_mod.redis_listener("redis://x")
    fake_manager._local_broadcast_to_project.assert_awaited_once_with(
        pid, {"action": "invalidate"}
    )
    fake_manager._local_send_to_user.assert_awaited_once_with(
        "u1", {"action": "notification", "title": "Hi"}
    )


@pytest.mark.asyncio
async def test_listener_reconnects_after_an_error():
    client = MagicMock()
    client.pubsub.side_effect = [ConnectionError("redis restarting"), FakePubSub([])]
    sleep = AsyncMock()
    with (
        patch.object(listener_mod.aioredis, "from_url", return_value=client),
        patch.object(listener_mod.asyncio, "sleep", sleep),
    ):
        await listener_mod.redis_listener("redis://x")
    sleep.assert_awaited_once_with(5)
    assert client.pubsub.call_count == 2
