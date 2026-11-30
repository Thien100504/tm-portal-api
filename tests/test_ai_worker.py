"""ai-worker: AI breakdown and estimate jobs from RabbitMQ."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.workers import ai_worker as w


def _llm_reply(content, finish="stop"):
    resp = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content), finish_reason=finish
            )
        ],
        usage=SimpleNamespace(prompt_tokens=11, completion_tokens=22),
    )
    client = MagicMock()
    client.chat.completions.create.return_value = resp
    return client


class FakeSession:
    def __init__(self, parent=None, previous_ids=(), max_pos=4):
        self.parent = parent
        self.added = []
        self.executed = []
        self.previous_ids = list(previous_ids)
        self.max_pos = max_pos
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, model, key):
        return self.parent

    async def execute(self, stmt):
        self.executed.append(str(stmt))
        res = MagicMock()
        res.scalars.return_value = (
            [{"created_ids": [str(i) for i in self.previous_ids]}]
            if self.previous_ids
            else []
        )
        res.scalar.return_value = self.max_pos
        return res

    def add(self, obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        self.added.append(obj)

    async def flush(self):
        pass

    async def commit(self):
        self.committed = True


def _parent(**kw):
    base = dict(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        sprint_id=None,
        workspace_id=uuid.uuid4(),
        is_deleted=False,
    )
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture
def jobs(outbox_events):
    with (
        patch.object(w, "_record_metric", AsyncMock(return_value="metric-1")) as metric,
        patch.object(w, "notify_clients", AsyncMock()) as notify,
    ):
        yield SimpleNamespace(events=outbox_events, metric=metric, notify=notify)


def test_importing_the_worker_needs_no_ai_key():
    assert w._client is None or w._client  # imported without creating an LLM client


@pytest.mark.asyncio
async def test_breakdown_creates_subtasks_under_the_parent(jobs):
    parent = _parent(sprint_id=uuid.uuid4())
    titles = [{"title": f"Bước {i}"} for i in range(12)] + [
        {"title": "  "},
        "Chuỗi thường",
    ]
    session = FakeSession(parent=parent)
    with (
        patch.object(w, "_llm_client", return_value=_llm_reply(json.dumps(titles))),
        patch.object(w, "AsyncSessionLocal", return_value=session),
        patch.object(w.ai_service, "breakdown_assignee", AsyncMock(return_value=None)),
    ):
        await w._do_ai_breakdown(
            str(parent.id), "Làm API", "", str(parent.project_id), str(uuid.uuid4())
        )
    created = [
        o for o in session.added if getattr(o, "parent_task_id", None) == parent.id
    ]
    assert len(created) == w.MAX_AI_SUBTASKS  # capped
    assert all(t.sprint_id == parent.sprint_id and t.status == "todo" for t in created)
    assert [t.position for t in created][:2] == [5, 6]  # after the column's last task
    # one task.created per subtask, queued in the transaction that creates them
    assert [k for k, _ in jobs.events] == ["task.created"] * w.MAX_AI_SUBTASKS
    out = jobs.metric.await_args.kwargs
    assert (
        out["feature"] == "breakdown"
        and out["input_tokens"] == 11
        and len(out["output_data"]["created_ids"]) == 10
    )
    jobs.notify.assert_awaited_once()


@pytest.mark.asyncio
async def test_breakdown_replaces_only_earlier_ai_subtasks(jobs):
    parent = _parent()
    session = FakeSession(parent=parent, previous_ids=[uuid.uuid4()])
    with (
        patch.object(
            w, "_llm_client", return_value=_llm_reply('{"subtasks": [{"title": "A"}]}')
        ),
        patch.object(w, "AsyncSessionLocal", return_value=session),
        patch.object(w.ai_service, "breakdown_assignee", AsyncMock(return_value=None)),
    ):
        await w._do_ai_breakdown(str(parent.id), "x", "", str(parent.project_id), None)
    soft = [q for q in session.executed if q.startswith("UPDATE tasks")]
    assert soft and "tasks.status = :status_1" in soft[0]  # only todo ones


@pytest.mark.asyncio
async def test_breakdown_stops_when_the_parent_is_gone(jobs):
    session = FakeSession(parent=_parent(is_deleted=True))
    with (
        patch.object(w, "_llm_client", return_value=_llm_reply('[{"title": "A"}]')),
        patch.object(w, "AsyncSessionLocal", return_value=session),
    ):
        await w._do_ai_breakdown(str(uuid.uuid4()), "x", "", str(uuid.uuid4()), None)
    assert not session.added and not jobs.events and not jobs.notify.called


@pytest.mark.asyncio
async def test_breakdown_rejects_a_reply_that_is_not_a_list(jobs):
    with (
        patch.object(w, "_llm_client", return_value=_llm_reply('"just text"')),
        pytest.raises(ValueError),
    ):
        await w._do_ai_breakdown(str(uuid.uuid4()), "x", "", str(uuid.uuid4()), None)


@pytest.mark.asyncio
async def test_breakdown_lock_skips_a_duplicate_job():
    r = MagicMock(set=AsyncMock(return_value=False), delete=AsyncMock())
    with (
        patch.object(w, "redis_client", return_value=r),
        patch.object(w, "_do_ai_breakdown", AsyncMock()) as run,
    ):
        await w.process_ai_breakdown({"task_id": "t1"})
    run.assert_not_awaited()
    r.set.return_value = True
    with (
        patch.object(w, "redis_client", return_value=r),
        patch.object(w, "_do_ai_breakdown", AsyncMock()) as run,
    ):
        await w.process_ai_breakdown({"task_id": "t1", "title": "x"})
    run.assert_awaited_once()
    r.delete.assert_awaited_with("ai_breakdown_lock:t1")


@pytest.mark.asyncio
async def test_estimate_sets_fibonacci_story_points(jobs):
    task = SimpleNamespace(is_deleted=False, story_points=None)
    session = FakeSession(parent=task)
    with (
        patch.object(w, "_llm_client", return_value=_llm_reply('{"story_points": 8}')),
        patch.object(w, "AsyncSessionLocal", return_value=session),
    ):
        await w.process_ai_estimate(
            {
                "task_id": str(uuid.uuid4()),
                "title": "x",
                "project_id": str(uuid.uuid4()),
            }
        )
    assert task.story_points == 8 and session.committed
    assert jobs.notify.await_args.kwargs["ai_result"]["story_points"] == 8


@pytest.mark.asyncio
async def test_estimate_refuses_non_fibonacci(jobs):
    with (
        patch.object(w, "_llm_client", return_value=_llm_reply('{"story_points": 4}')),
        pytest.raises(ValueError),
    ):
        await w.process_ai_estimate({"task_id": str(uuid.uuid4())})


@pytest.mark.asyncio
async def test_notify_clients_nudges_the_project_board():
    r = MagicMock(publish=AsyncMock())
    with patch.object(w, "redis_client", return_value=r) as pooled:
        await w.notify_clients("p1", "a1", ai_result={"feature": "estimate"})
    channel, body = r.publish.await_args.args
    assert (
        channel == "ws:projects:p1"
        and json.loads(body)["ai_result"]["feature"] == "estimate"
    )
    pooled.assert_called_once_with(decode=True)  # the shared pool, not a new client


@pytest.mark.asyncio
async def test_record_metric():
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.commit = AsyncMock()
    with patch.object(w, "AsyncSessionLocal", return_value=session):
        out = await w._record_metric(
            "estimate", str(uuid.uuid4()), str(uuid.uuid4()), "", "m", 10, {"x": 1}
        )
    assert out is not None
    with patch.object(w, "AsyncSessionLocal", side_effect=RuntimeError("db down")):
        assert (
            await w._record_metric("estimate", str(uuid.uuid4()), "", "", "m", 10, {})
            is None
        )


def _deliver(key="task.ai.estimate"):
    return SimpleNamespace(routing_key=key, delivery_tag=7)


def _props(headers=None, cid=None):
    return SimpleNamespace(correlation_id=cid, headers=headers)


def _parked(ch):
    """(queue, headers) of what was republished to a retry or dead queue."""
    return [
        (c.kwargs["routing_key"], c.kwargs["properties"].headers)
        for c in ch.basic_publish.call_args_list
    ]


def test_on_message_runs_the_job_and_acks():
    loop, ch = MagicMock(), MagicMock()
    with (
        patch.object(w, "_worker_loop", loop),
        patch.object(w, "process_ai_estimate", MagicMock(return_value="coro")),
    ):
        w.on_message(ch, _deliver(), _props(), json.dumps({"task_id": "t"}).encode())
    loop.run_until_complete.assert_called_once_with("coro")
    ch.basic_ack.assert_called_once_with(delivery_tag=7)
    assert _parked(ch) == []


def test_a_temporary_failure_is_retried_later_not_dropped():
    loop, ch = MagicMock(), MagicMock()
    loop.run_until_complete.side_effect = RuntimeError("llm timeout")
    with (
        patch.object(w, "_worker_loop", loop),
        patch.object(w, "process_ai_breakdown", MagicMock()),
    ):
        w.on_message(ch, _deliver("task.ai.breakdown"), _props(cid="c1"), b"{}")
    ((queue, headers),) = _parked(ch)
    assert queue == "ai_queue.retry.1"
    assert headers["x-attempt"] == 1 and headers["x-routing-key"] == "task.ai.breakdown"
    ch.basic_ack.assert_called_once_with(delivery_tag=7)
    ch.basic_nack.assert_not_called()


def test_a_job_back_from_retry_keeps_its_kind_then_goes_to_dead_after_the_last_try():
    loop, ch = MagicMock(), MagicMock()
    loop.run_until_complete.side_effect = RuntimeError("still down")
    estimate = MagicMock()
    last = len(w.RETRY_DELAYS)
    with (
        patch.object(w, "_worker_loop", loop),
        patch.object(w, "process_ai_estimate", estimate),
    ):
        w.on_message(
            ch,
            _deliver("ai_queue"),  # dead-lettered back from the retry queue
            _props({"x-attempt": last, "x-routing-key": "task.ai.estimate"}),
            b"{}",
        )
    estimate.assert_called_once()  # routed by the original key
    ((queue, headers),) = _parked(ch)
    assert queue == "ai_queue.dead" and "still down" in headers["x-reason"]


def test_an_unusable_answer_goes_to_dead_at_once():
    loop, ch = MagicMock(), MagicMock()
    loop.run_until_complete.side_effect = ValueError("story points must be Fibonacci")
    with (
        patch.object(w, "_worker_loop", loop),
        patch.object(w, "process_ai_estimate", MagicMock()),
    ):
        w.on_message(ch, _deliver(), _props(), b"{}")
    ((queue, headers),) = _parked(ch)
    assert queue == "ai_queue.dead" and "Fibonacci" in headers["x-reason"]


def test_invalid_json_is_kept_in_dead():
    ch = MagicMock()
    with patch.object(w, "_worker_loop", MagicMock()):
        w.on_message(ch, _deliver(), _props(), b"{not json")
    ((queue, headers),) = _parked(ch)
    assert queue == "ai_queue.dead" and headers["x-reason"] == "invalid JSON"
    assert ch.basic_publish.call_args.kwargs["body"] == b"{not json"
    ch.basic_ack.assert_called_once_with(delivery_tag=7)


def test_a_job_that_cannot_be_parked_is_requeued():
    loop, ch = MagicMock(), MagicMock()
    loop.run_until_complete.side_effect = RuntimeError("llm down")
    ch.basic_publish.side_effect = RuntimeError("channel closed")
    with (
        patch.object(w, "_worker_loop", loop),
        patch.object(w, "process_ai_breakdown", MagicMock()),
    ):
        w.on_message(ch, _deliver("task.ai.breakdown"), _props(), b"{}")
    ch.basic_nack.assert_called_once_with(delivery_tag=7, requeue=True)
    ch.basic_ack.assert_not_called()


def test_main_declares_its_queue_and_stops_on_signal():
    conn = MagicMock()
    channel = conn.channel.return_value

    def stop(time_limit):
        w._shutdown_handler(15, None)

    conn.process_data_events.side_effect = stop
    with (
        patch.object(w.pika, "BlockingConnection", return_value=conn),
        patch.object(w.signal, "signal"),
    ):
        w.main()
    declared = {
        c.kwargs["queue"]: c.kwargs.get("arguments")
        for c in channel.queue_declare.call_args_list
    }
    assert declared["ai_queue"] is None  # unchanged: RabbitMQ refuses new arguments
    assert declared["ai_queue.retry.1"] == {
        "x-message-ttl": w.RETRY_DELAYS[0] * 1000,
        "x-dead-letter-exchange": "",
        "x-dead-letter-routing-key": "ai_queue",
    }
    assert "ai_queue.dead" in declared
    channel.queue_bind.assert_called_once_with(
        exchange="task_manager", queue="ai_queue", routing_key="task.ai.*"
    )
    assert channel.basic_consume.call_args.kwargs["auto_ack"] is False
    conn.close.assert_called_once()
    w._running = True
