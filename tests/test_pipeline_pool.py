"""The event pipeline's audit write must not wait for a pool connection while the
request still holds one (load test: 12 % errors, p95 30 s at 50-200 users)."""

import asyncio
from unittest.mock import MagicMock, patch

import pytest
from fastapi import BackgroundTasks

import app.database
from app.events.pipeline import EventContext, EventHandler, Pipeline


class _Pool:
    """A one-connection pool: a session holds the only connection until it closes."""

    def __init__(self):
        self.sem = asyncio.Semaphore(1)
        self.written = []

    def __call__(self):
        pool = self

        class _Session:
            async def __aenter__(self):
                await pool.sem.acquire()
                return self

            async def __aexit__(self, *exc):
                pool.sem.release()

            def add(self, obj):
                pool.written.append(obj)

            async def commit(self):
                pass

        return _Session()


class _Noop(EventHandler):
    name = "noop"

    async def handle(self, ctx):
        pass


async def _request(pool, background):
    """What FastAPI does: the request's session stays open while the response,
    background tasks included, is sent, and closes afterwards."""
    async with pool():  # get_db
        ctx = EventContext(
            db=MagicMock(),
            background_tasks=background,
            event_type="task.created",
            task=MagicMock(),
            actor=MagicMock(),
        )
        await Pipeline("t", [_Noop()]).run(ctx)
        await background()  # response sent, background tasks run


@pytest.mark.asyncio
async def test_audit_write_does_not_wait_on_the_requests_own_connection():
    pool = _Pool()
    with patch.object(app.database, "AsyncSessionLocal", pool):
        await asyncio.wait_for(_request(pool, BackgroundTasks()), timeout=2)
        for _ in range(50):  # the detached audit write runs after the request
            if pool.written:
                break
            await asyncio.sleep(0.01)
    assert len(pool.written) == 1
    assert pool.written[0].event_type == "task.created"


@pytest.mark.asyncio
async def test_many_requests_on_a_small_pool_all_finish():
    pool = _Pool()
    with patch.object(app.database, "AsyncSessionLocal", pool):
        await asyncio.wait_for(
            asyncio.gather(*(_request(pool, BackgroundTasks()) for _ in range(20))),
            timeout=5,
        )
        for _ in range(100):
            if len(pool.written) == 20:
                break
            await asyncio.sleep(0.01)
    assert len(pool.written) == 20


@pytest.mark.asyncio
async def test_audit_write_is_not_a_request_background_task():
    bg = MagicMock(spec=BackgroundTasks)
    ctx = EventContext(
        db=MagicMock(),
        background_tasks=bg,
        event_type="task.updated",
        task=MagicMock(),
        actor=MagicMock(),
    )
    with patch("app.events.pipeline._persist_execution") as persist:
        persist.return_value = asyncio.sleep(0)
        await Pipeline("t", [_Noop()]).run(ctx)
        await asyncio.sleep(0)
    bg.add_task.assert_not_called()
    persist.assert_called_once()
