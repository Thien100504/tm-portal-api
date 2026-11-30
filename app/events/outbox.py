"""
Transactional outbox for the events sent to RabbitMQ.

enqueue() adds the event to the caller's database session, so it is committed
together with the change it describes, or rolled back with it: an event exists
exactly when its change does. After the commit, the events are published by
dispatch(): right away in the same process (kick, after_commit), and again by
automation-worker on every scan for anything left (a process stopped between
the commit and the publish, RabbitMQ down). A row is deleted once the broker
has confirmed it, so an event is published at least once; worker.notify
de-duplicates.

after_commit() is also how other side effects that must not run before the
data is visible (WebSocket invalidations) wait for the commit.
"""

import asyncio
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import event, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.logging_config import correlation_id_var
from app.models.outbox import OutboxEvent

logger = logging.getLogger(__name__)

BATCH = 200
# An event no queue is bound for (ai-worker stopped...) is tried again after
# 30 s, 1 min, 2 min... up to 1 h, and dropped (logged) after MAX_ATTEMPTS, about
# 13 hours: a poison message must not stay forever. A broker failure (down,
# refused connection, nack) is not the event's fault: it never counts, and the
# event waits as long as it takes.
MAX_ATTEMPTS = 20
BACKOFF_FIRST = 30  # seconds
BACKOFF_MAX = 3600
# After a broker failure, kicks from requests stop trying for a while: every
# user action would otherwise wait for a failing connection while holding a
# database connection. automation-worker's scans still try (dispatch).
BROKER_COOLDOWN = 15  # seconds
_broker_down_until = 0.0
_HOOKS = "after_commit_hooks"
_LISTENING = "after_commit_listening"
_tasks: set[asyncio.Task] = set()


def _spawn(coro) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _tasks.add(task)  # keep a reference until it is done
    task.add_done_callback(_tasks.discard)


async def _safe(fn: Callable[[], Awaitable[Any]]) -> None:
    try:
        await fn()
    except Exception:
        logger.exception("After-commit action failed")


def _run_hooks(session) -> None:
    for fn in session.info.pop(_HOOKS, []):
        _spawn(_safe(fn))


def _drop_hooks(session) -> None:
    session.info.pop(_HOOKS, None)


def _on_next_commit(db: AsyncSession, fn: Callable[[], Awaitable[Any]]) -> None:
    sync = db.sync_session
    if not sync.info.get(_LISTENING):
        event.listen(sync, "after_commit", _run_hooks)
        event.listen(sync, "after_rollback", _drop_hooks)
        sync.info[_LISTENING] = True
    hooks = sync.info.setdefault(_HOOKS, [])
    if fn not in hooks:
        hooks.append(fn)


async def after_commit(db: AsyncSession, fn: Callable[[], Awaitable[Any]]) -> None:
    """Run fn() once the session's transaction commits, never if it rolls back.
    With no transaction open (the change is already committed), run it now."""
    if db.in_transaction():
        _on_next_commit(db, fn)
    else:
        await _safe(fn)


def _json_safe(payload: dict[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(payload, default=str, ensure_ascii=False))


def enqueue(db: AsyncSession, routing_key: str, payload: dict[str, Any]) -> None:
    """Add the event to db's transaction; it is published after the commit."""
    body = dict(payload)
    body.setdefault("event", routing_key)
    cid = correlation_id_var.get("-")
    if cid != "-":
        body.setdefault("correlation_id", cid)
    db.add(OutboxEvent(routing_key=routing_key, payload=_json_safe(body)))
    # the row only becomes visible with the next commit, even when no
    # transaction is open yet (db.add begins one at the flush)
    _on_next_commit(db, kick)


# ── publishing ──────────────────────────────────────────────────────────────

_running = False
_again = False


async def kick() -> None:
    """Publish what is waiting; one dispatch at a time per process (a kick that
    arrives meanwhile makes it run once more)."""
    global _running, _again
    if time.monotonic() < _broker_down_until:
        return  # RabbitMQ failed a moment ago: automation-worker will retry
    if _running:
        _again = True
        return
    _running = True
    try:
        while True:
            _again = False
            await dispatch()
            if not _again:
                break
    finally:
        _running = False


async def dispatch(limit: int = BATCH) -> int:
    """Publish the waiting events in order; returns how many the broker confirmed.

    Rows are locked with SKIP LOCKED, so the API processes and automation-worker
    never publish the same row twice at the same time. An event no queue is
    bound for is skipped and tried again after a growing delay; when the broker
    itself fails, nothing is counted against the event and the batch stops.
    """
    from app.database import AsyncSessionLocal
    from app.events.publisher import publish_once

    global _broker_down_until
    sent = 0
    now = datetime.now(UTC)
    async with AsyncSessionLocal() as db:
        rows = (
            (
                await db.execute(
                    select(OutboxEvent)
                    .where(
                        or_(
                            OutboxEvent.next_attempt_at.is_(None),
                            OutboxEvent.next_attempt_at <= now,
                        )
                    )
                    .order_by(OutboxEvent.id)
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            error = await asyncio.to_thread(publish_once, row.routing_key, row.payload)
            if error is None:
                await db.delete(row)
                sent += 1
                continue
            row.last_error = error[:500]
            if not error.startswith("unroutable"):
                # the broker failed, not the event: count nothing, stop here
                _broker_down_until = time.monotonic() + BROKER_COOLDOWN
                break
            row.attempts += 1
            if row.attempts >= MAX_ATTEMPTS:
                logger.error(
                    "Event %s #%s dropped: no queue took it in %d attempts (%s)",
                    row.routing_key,
                    row.id,
                    row.attempts,
                    error,
                )
                await db.delete(row)
            else:
                delay = min(BACKOFF_FIRST * 2 ** (row.attempts - 1), BACKOFF_MAX)
                row.next_attempt_at = now + timedelta(seconds=delay)
        await db.commit()
    if sent:
        logger.info("Outbox: %d event(s) published", sent)
    return sent
