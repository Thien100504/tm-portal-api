"""The transactional outbox: events commit with their change, are published
after the commit, and wait in the table while RabbitMQ cannot take them."""

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from app.events import outbox
from app.logging_config import correlation_id_var
from app.models.outbox import OutboxEvent

# the real functions: the autouse outbox_events fixture replaces the module's
from app.events.outbox import after_commit as real_after_commit  # noqa: E402
from app.events.outbox import dispatch as real_dispatch  # noqa: E402
from app.events.outbox import enqueue as real_enqueue  # noqa: E402
from app.events.outbox import kick as real_kick  # noqa: E402


async def _settle():
    for _ in range(3):
        await asyncio.sleep(0)


# ── enqueue ─────────────────────────────────────────────────────────────────


def test_enqueue_adds_a_row_to_the_callers_transaction():
    db = MagicMock()
    task_id = uuid.uuid4()
    token = correlation_id_var.set("req-42")
    try:
        with patch.object(outbox, "_on_next_commit") as on_commit:
            real_enqueue(
                db,
                "task.created",
                {"task_id": task_id, "at": datetime(2026, 12, 1, tzinfo=UTC)},
            )
    finally:
        correlation_id_var.reset(token)
    (row,) = db.add.call_args.args
    assert isinstance(row, OutboxEvent) and row.routing_key == "task.created"
    assert row.payload == {
        "task_id": str(task_id),  # JSON-safe for the JSONB column
        "at": "2026-12-01 00:00:00+00:00",
        "event": "task.created",
        "correlation_id": "req-42",  # kept for the publish, which happens later
    }
    db.commit.assert_not_called()  # the caller commits, with its change
    assert on_commit.call_args.args == (db, outbox.kick)


# ── after the commit, never after a rollback ────────────────────────────────


@pytest.mark.asyncio
async def test_after_commit_waits_for_the_commit():
    db = AsyncSession()  # no database needed: the session events are what matter
    done = AsyncMock()
    await db.begin()
    await real_after_commit(db, done)
    await _settle()
    done.assert_not_awaited()  # not visible yet: clients would read old data
    await db.commit()
    await _settle()
    done.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_rollback_drops_what_waited_for_the_commit():
    db = AsyncSession()
    done = AsyncMock()
    await db.begin()
    await real_after_commit(db, done)
    await db.rollback()
    await db.begin()
    await db.commit()  # a later commit does not run it either
    await _settle()
    done.assert_not_awaited()


@pytest.mark.asyncio
async def test_without_an_open_transaction_it_runs_now():
    db = AsyncSession()
    done = AsyncMock()
    await real_after_commit(db, done)
    done.assert_awaited_once()


@pytest.mark.asyncio
async def test_one_publish_per_commit_however_many_events():
    db = AsyncSession()
    await db.begin()
    with patch.object(outbox, "kick", AsyncMock()) as kick:
        outbox._on_next_commit(db, outbox.kick)
        outbox._on_next_commit(db, outbox.kick)
        await db.commit()
        await _settle()
    kick.assert_awaited_once()


# ── dispatch ────────────────────────────────────────────────────────────────


def _row(n, key="task.created"):
    return SimpleNamespace(
        id=n,
        routing_key=key,
        payload={"n": n},
        attempts=0,
        last_error=None,
        next_attempt_at=None,
    )


@pytest.fixture(autouse=True)
def _broker_up():
    outbox._broker_down_until = 0.0
    yield
    outbox._broker_down_until = 0.0


def _session_with(rows):
    db = MagicMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = rows
    db.execute = AsyncMock(return_value=result)
    db.delete = AsyncMock()
    db.commit = AsyncMock()
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=db)
    cm.__aexit__ = AsyncMock(return_value=False)
    return db, cm


@pytest.mark.asyncio
async def test_dispatch_publishes_in_order_and_deletes_what_the_broker_took():
    rows = [_row(1), _row(2, "task.ai.breakdown"), _row(3)]
    db, cm = _session_with(rows)
    outcomes = {1: None, 2: "unroutable: no queue bound", 3: None}
    with (
        patch("app.database.AsyncSessionLocal", return_value=cm),
        patch(
            "app.events.publisher.publish_once",
            side_effect=lambda k, p: outcomes[p["n"]],
        ),
    ):
        assert await real_dispatch() == 2
    assert [c.args[0].id for c in db.delete.await_args_list] == [1, 3]
    # nothing listens to the AI jobs yet (ai-worker off): kept, tried again in 30 s,
    # and it does not hold back the events after it
    assert rows[1].attempts == 1 and rows[1].last_error.startswith("unroutable")
    wait = (rows[1].next_attempt_at - datetime.now(UTC)).total_seconds()
    assert 25 < wait <= 30
    db.commit.assert_awaited_once()
    query = str(db.execute.await_args.args[0].compile(dialect=postgresql.dialect()))
    assert "ORDER BY event_outbox.id" in query and "SKIP LOCKED" in query
    assert (
        "event_outbox.next_attempt_at IS NULL OR event_outbox.next_attempt_at <="
        in query
    )


@pytest.mark.asyncio
async def test_dispatch_stops_when_the_broker_is_down():
    rows = [_row(1), _row(2)]
    db, cm = _session_with(rows)
    with (
        patch("app.database.AsyncSessionLocal", return_value=cm),
        patch(
            "app.events.publisher.publish_once",
            return_value="AMQPConnectionError: down",
        ) as publish,
    ):
        assert await real_dispatch() == 0
    assert publish.call_count == 1  # the rest waits for the next dispatch
    # the broker failed, not the event: nothing counted, no delay added
    assert rows[0].attempts == 0 and rows[0].next_attempt_at is None
    assert rows[0].last_error.startswith("AMQPConnectionError")
    db.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_long_broker_outage_never_drops_an_event():
    # RabbitMQ down while users keep working: every action used to count an
    # attempt against the oldest event, which was dropped after 20 of them
    row = _row(1)
    row.attempts = outbox.MAX_ATTEMPTS - 1  # even one step from the limit
    db, cm = _session_with([row])
    with (
        patch("app.database.AsyncSessionLocal", return_value=cm),
        patch(
            "app.events.publisher.publish_once", return_value="ConnectionClosed: down"
        ),
    ):
        for _ in range(50):
            await real_dispatch()
    db.delete.assert_not_awaited()
    assert row.attempts == outbox.MAX_ATTEMPTS - 1


@pytest.mark.asyncio
async def test_unroutable_events_wait_longer_each_time_up_to_an_hour():
    row = _row(1, "task.ai.estimate")
    db, cm = _session_with([row])
    waits = []
    with (
        patch("app.database.AsyncSessionLocal", return_value=cm),
        patch(
            "app.events.publisher.publish_once",
            return_value="unroutable: no queue bound",
        ),
    ):
        for _ in range(10):
            await real_dispatch()
            waits.append(
                round((row.next_attempt_at - datetime.now(UTC)).total_seconds() / 30)
                * 30
            )
    assert waits == [30, 60, 120, 240, 480, 960, 1920, 3600, 3600, 3600]
    db.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_poison_event_is_dropped_after_max_attempts():
    row = _row(1, "task.ai.estimate")
    row.attempts = outbox.MAX_ATTEMPTS - 1
    db, cm = _session_with([row])
    with (
        patch("app.database.AsyncSessionLocal", return_value=cm),
        patch(
            "app.events.publisher.publish_once",
            return_value="unroutable: no queue bound",
        ),
    ):
        await real_dispatch()
    db.delete.assert_awaited_once_with(row)


# ── kick: one dispatch at a time per process ────────────────────────────────


@pytest.mark.asyncio
async def test_requests_stop_trying_for_a_moment_after_a_broker_failure():
    row = _row(1)
    db, cm = _session_with([row])
    with (
        patch("app.database.AsyncSessionLocal", return_value=cm),
        patch(
            "app.events.publisher.publish_once",
            return_value="AMQPConnectionError: down",
        ),
        patch.object(
            outbox, "dispatch", AsyncMock(side_effect=real_dispatch)
        ) as dispatch,
    ):
        await real_kick()  # tries, the broker fails
        await real_kick()  # within the cooldown: no attempt, the request goes on
        assert dispatch.await_count == 1
        outbox._broker_down_until = 0.0  # the cooldown is over
        await real_kick()
        assert dispatch.await_count == 2


@pytest.mark.asyncio
async def test_kicks_during_a_dispatch_add_one_more_round_not_one_each():
    gate = asyncio.Event()
    calls = 0

    async def slow_dispatch():
        nonlocal calls
        calls += 1
        if calls == 1:
            await gate.wait()
        return 0

    with patch.object(outbox, "dispatch", slow_dispatch):
        first = asyncio.create_task(real_kick())
        await _settle()
        await asyncio.gather(real_kick(), real_kick(), real_kick())  # return at once
        gate.set()
        await first
    assert calls == 2
