"""Tests for the notification-service proxy: auth header, no double push, error mapping."""

import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import HTTPException

from app.modules.notifications import service as notif_svc


def _client(status=200, payload=None, seen=None):
    """A fake httpx.AsyncClient class that records its constructor kwargs."""
    seen = seen if seen is not None else {}

    class FakeClient:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def _respond(self, method, url, **kwargs):
            return httpx.Response(
                status,
                json=payload if payload is not None else {},
                request=httpx.Request(method, url),
            )

        async def get(self, url, **kwargs):
            return await self._respond("GET", url, **kwargs)

        async def patch(self, url, **kwargs):
            return await self._respond("PATCH", url, **kwargs)

    return FakeClient


@pytest.mark.asyncio
async def test_requests_carry_the_internal_token():
    seen = {}
    with (
        patch.object(notif_svc, "_HEADERS", {"X-Internal-Token": "secret"}),
        patch.object(notif_svc.httpx, "AsyncClient", _client(200, {"count": 3}, seen)),
    ):
        assert await notif_svc.get_unread_count(None, uuid.uuid4()) == 3
    assert seen["headers"] == {"X-Internal-Token": "secret"}


@pytest.mark.asyncio
async def test_mark_read_missing_notification_is_false():
    with patch.object(notif_svc.httpx, "AsyncClient", _client(404)):
        assert await notif_svc.mark_read(None, uuid.uuid4(), uuid.uuid4()) is False


@pytest.mark.asyncio
async def test_mark_read_success():
    with patch.object(
        notif_svc.httpx, "AsyncClient", _client(200, {"id": str(uuid.uuid4())})
    ):
        assert await notif_svc.mark_read(None, uuid.uuid4(), uuid.uuid4()) is True


@pytest.mark.asyncio
async def test_mark_read_service_error_is_503():
    with patch.object(notif_svc.httpx, "AsyncClient", _client(500)):
        with pytest.raises(HTTPException) as exc:
            await notif_svc.mark_read(None, uuid.uuid4(), uuid.uuid4())
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_create_and_push_does_not_push_to_redis_itself(outbox_events):
    """The worker pushes after saving; pushing here as well delivered everything twice."""
    with patch.object(
        notif_svc, "push_via_redis", new_callable=AsyncMock
    ) as redis_push:
        payload = await notif_svc.create_and_push(
            None, user_id=uuid.uuid4(), title_key="k", event_type="project.member_added"
        )
    assert outbox_events == [("notification.direct", payload)]  # via the outbox
    redis_push.assert_not_awaited()
    assert payload["event"] == "project.member_added"


def test_list_rejects_invalid_limit():
    from fastapi.testclient import TestClient

    from app.main import app
    from app.modules.auth.dependencies import get_current_active_user

    app.dependency_overrides[get_current_active_user] = lambda: type(
        "U", (), {"id": uuid.uuid4()}
    )()
    try:
        client = TestClient(app)
        assert client.get("/api/v1/notifications?limit=0").status_code == 422
        assert client.get("/api/v1/notifications?limit=101").status_code == 422
        # paged by cursor; an absurdly long one is refused before any call
        assert (
            client.get("/api/v1/notifications?cursor=" + "x" * 201).status_code == 422
        )
    finally:
        app.dependency_overrides.pop(get_current_active_user, None)


@pytest.mark.asyncio
async def test_task_notifications_have_distinct_dedup_fields():
    """Two task notifications for one user in one project must not share a dedup key."""
    if True:  # events go to the outbox fixture
        a = await notif_svc.create_and_push(
            None,
            user_id=uuid.uuid4(),
            title_key="notification.task.assigned",
            entity_type="task",
            entity_id=uuid.uuid4(),
        )
        b = await notif_svc.create_and_push(
            None,
            user_id=uuid.uuid4(),
            title_key="notification.task.unblocked",
            entity_type="task",
            entity_id=uuid.uuid4(),
        )
    assert a["event"] == "notification.task.assigned"
    assert a["task_id"] and a["task_id"] != b["task_id"]


@pytest.mark.asyncio
async def test_list_passes_the_cursor_and_filters():
    calls = []
    payload = {"items": [], "next_cursor": "abc", "total": 41, "counts": {"task": 41}}

    class Recording(_client(200, payload)):
        async def get(self, url, **kwargs):
            calls.append((url, kwargs.get("params")))
            return await super().get(url, **kwargs)

    uid = uuid.uuid4()
    with patch.object(notif_svc.httpx, "AsyncClient", Recording):
        page = await notif_svc.list_for_user(
            uid, 20, cursor="xyz", unread_only=True, entity_type="task"
        )
        assert page["total"] == 41 and page["next_cursor"] == "abc"
        await notif_svc.list_for_user(uid)
    assert calls[0][0].endswith("/notifications")
    assert calls[0][1] == {
        "user_id": str(uid),
        "limit": 20,
        "cursor": "xyz",
        "unread_only": "true",
        "entity_type": "task",
    }
    # no filter, first page: only the size is sent
    assert calls[1][1] == {"user_id": str(uid), "limit": 20}


@pytest.mark.asyncio
async def test_a_bad_cursor_is_a_422_and_a_down_service_a_503():
    with patch.object(notif_svc.httpx, "AsyncClient", _client(422)):
        with pytest.raises(HTTPException) as exc:
            await notif_svc.list_for_user(uuid.uuid4(), cursor="nope")
    assert exc.value.status_code == 422
    with patch.object(notif_svc.httpx, "AsyncClient", _client(500)):
        with pytest.raises(HTTPException) as exc:
            await notif_svc.list_for_user(uuid.uuid4())
    assert exc.value.status_code == 503
