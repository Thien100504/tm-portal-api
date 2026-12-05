"""Connecting a group or topic to Telegram with a one-time link code."""

import uuid
from unittest.mock import AsyncMock, patch

import pytest

from app.modules.telegram import service


class FakeRedis:
    def __init__(self):
        self.data = {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    async def delete(self, key):
        self.data.pop(key, None)


@pytest.fixture
def redis():
    fake = FakeRedis()
    fake.data["tg:bot"] = "TaskFlowBot"
    with (
        patch.object(service, "redis_client", return_value=fake),
        patch.object(service, "_token", return_value="123:abc"),
    ):
        yield fake


def _update(uid, text, chat=None, **msg):
    return {
        "update_id": uid,
        "message": {
            "text": text,
            "chat": chat
            or {"id": -1001, "title": "Team", "type": "supergroup", "is_forum": True},
            **msg,
        },
    }


@pytest.mark.asyncio
async def test_a_code_sent_in_the_group_links_that_chat(redis):
    user = uuid.uuid4()
    link = await service.create_link("group", user, None)
    assert service.CODE_RE.fullmatch(link.code)

    calls = []

    async def fake_call(method, **params):
        calls.append((method, params))
        if method == "getUpdates":
            return [
                _update(7, "hello"),
                _update(8, f"/link@OtherBot {link.code}"),  # another bot's command
                _update(9, f"/link@taskflowbot {link.code.lower()}"),
            ]
        return {}

    with patch.object(service, "_call", side_effect=fake_call):
        assert await service.get_link(link.code, uuid.uuid4()) is None  # not theirs
        own = await service.get_link(link.code, user)
        found = await service.link_result(own)

    assert found == {
        "chat_id": "-1001",
        "chat_title": "Team",
        "chat_type": "supergroup",
        "is_forum": True,
        "topic": None,
    }
    assert redis.data["tg:offset"] == "10"  # read updates are confirmed
    sent = [p for m, p in calls if m == "sendMessage"]
    assert len(sent) == 1 and sent[0]["chat_id"] == -1001
    assert "Connected" in sent[0]["text"]


@pytest.mark.asyncio
async def test_a_code_sent_in_a_topic_returns_its_id_and_name(redis):
    user = uuid.uuid4()
    link = await service.create_link("topic", user, uuid.uuid4())

    async def fake_call(method, **params):
        if method == "getUpdates":
            return [
                _update(
                    3,
                    f"/link@TaskFlowBot {link.code}",
                    is_topic_message=True,
                    message_thread_id=42,
                    reply_to_message={"forum_topic_created": {"name": "Kiệt"}},
                )
            ]
        assert params.get("message_thread_id") == 42  # the reply goes to the topic
        return {}

    with patch.object(service, "_call", side_effect=fake_call):
        found = await service.link_result(await service.get_link(link.code, user))
    assert found["topic"] == {"id": "42", "name": "Kiệt"}


@pytest.mark.asyncio
async def test_pending_until_the_code_arrives_and_one_poll_at_a_time(redis):
    user = uuid.uuid4()
    link = await service.create_link("group", user, None)
    get_updates = AsyncMock(return_value=[])
    with patch.object(service, "_call", get_updates):
        assert await service.link_result(link) is None
        redis.data["tg:poll:lock"] = "1"  # another request is polling
        assert await service.link_result(link) is None
    assert get_updates.await_count == 1


@pytest.mark.asyncio
async def test_no_token_means_not_configured():
    with patch.object(service, "_token", return_value=""):
        assert await service.bot_username() is None
        with pytest.raises(service.TelegramError) as exc:
            await service._call("getMe")
    assert exc.value.code == "telegram.not_configured"


@pytest.mark.asyncio
async def test_telegram_errors_never_carry_the_token():
    import httpx

    class Boom:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json):
            raise httpx.ConnectError(f"cannot reach {url}")

    with (
        patch.object(service, "_token", return_value="123:secret"),
        patch.object(service.httpx, "AsyncClient", return_value=Boom()),
    ):
        with pytest.raises(service.TelegramError) as exc:
            await service._call("getUpdates")
    assert exc.value.code == "telegram.unreachable"
    assert "secret" not in str(exc.value) and exc.value.__cause__ is None


def test_unknown_or_malformed_codes_are_not_looked_up():
    assert not service.CODE_RE.fullmatch("../x")
    assert not service.CODE_RE.fullmatch("ABCD0OIL")  # ambiguous letters are not issued


@pytest.mark.asyncio
async def test_a_topic_code_sent_outside_a_topic_can_be_sent_again(redis):
    user = uuid.uuid4()
    link = await service.create_link("topic", user, uuid.uuid4())
    batches = [
        [_update(1, f"/link@TaskFlowBot {link.code}")],  # in the group, not a topic
        [
            _update(
                2,
                f"/link@TaskFlowBot {link.code}",
                is_topic_message=True,
                message_thread_id=5,
            )
        ],
    ]
    replies = []

    async def fake_call(method, **params):
        if method == "getUpdates":
            return batches.pop(0)
        replies.append(params["text"])
        return {}

    with patch.object(service, "_call", side_effect=fake_call):
        assert await service.link_result(link) is None
        found = await service.link_result(link)
    assert found["topic"] == {"id": "5", "name": None}
    assert "topic" in replies[0] and "Connected" in replies[1]


@pytest.mark.asyncio
async def test_the_bot_name_is_public_and_links_need_sign_in():
    from httpx import ASGITransport, AsyncClient

    from app.main import app

    with patch.object(service, "bot_username", AsyncMock(return_value="TaskFlowBot")):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://t"
        ) as c:
            bot = await c.get("/api/v1/telegram/bot")
            link = await c.post("/api/v1/telegram/links", json={"kind": "group"})
    assert bot.status_code == 200
    assert bot.json() == {"configured": True, "username": "TaskFlowBot"}
    assert link.status_code == 401


@pytest.mark.asyncio
async def test_a_code_works_once_the_first_chat_to_send_it_wins(redis):
    """Someone else who saw the code and sends it later changes nothing."""
    user = uuid.uuid4()
    link = await service.create_link("group", user, None)
    replies = []

    async def fake_call(method, **params):
        if method == "getUpdates":
            return [
                _update(20, f"/link {link.code}"),
                _update(
                    21,
                    f"/link {link.code}",
                    chat={"id": -2002, "title": "Other", "type": "group"},
                ),
            ]
        replies.append(params)
        return {}

    with patch.object(service, "_call", side_effect=fake_call):
        await service.poll_updates()
        found = await service.link_result(await service.get_link(link.code, user))

    assert found["chat_id"] == "-1001" and found["chat_title"] == "Team"
    assert "already used" in replies[1]["text"]  # the second chat is told so
