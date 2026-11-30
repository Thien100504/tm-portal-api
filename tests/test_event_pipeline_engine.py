"""The event pipeline: order, parallel steps, retries, skips, revert when a
sequential step fails, best-effort parallel steps."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.events import pipeline as pl
from app.events.pipeline import (
    EventContext,
    EventHandler,
    Parallel,
    Pipeline,
    RetryPolicy,
)


def _ctx():
    return EventContext(
        db=MagicMock(),
        background_tasks=MagicMock(),
        event_type="task.updated",
        task=SimpleNamespace(id="t1"),
        actor=SimpleNamespace(full_name="Lan"),
    )


class Recorder(EventHandler):
    def __init__(self, name, log, fail_times=0, run=True, retry=None):
        self.name, self.log, self.fail_times, self.run_it = name, log, fail_times, run
        self.retry = retry or pl.NO_RETRY
        self.reverted = False

    async def should_run(self, ctx):
        return self.run_it

    async def handle(self, ctx):
        self.log.append(self.name)
        if self.fail_times:
            self.fail_times -= 1
            raise RuntimeError(f"{self.name} failed")

    async def revert(self, ctx, error):
        self.reverted = True


@pytest.fixture(autouse=True)
def no_persist_no_sleep():
    async def instant(_s):
        return None

    with (
        patch.object(pl, "_spawn", lambda coro: coro.close()),
        patch.object(pl.asyncio, "sleep", instant),
    ):
        yield


@pytest.mark.asyncio
async def test_steps_run_in_order_and_skips_are_reported():
    log = []
    results = await Pipeline(
        "t-order",
        [Recorder("a", log), Recorder("b", log, run=False), Recorder("c", log)],
    ).run(_ctx())
    assert log == ["a", "c"]
    assert [(r.handler_name, r.status) for r in results] == [
        ("a", "success"),
        ("b", "skipped"),
        ("c", "success"),
    ]


@pytest.mark.asyncio
async def test_retry_policy_then_success():
    log = []
    h = Recorder(
        "flaky", log, fail_times=2, retry=RetryPolicy(max_retries=2, backoff_base=0.01)
    )
    (r,) = await Pipeline("t-retry", [h]).run(_ctx())
    assert r.status == "retried" and r.attempts == 3 and log == ["flaky"] * 3
    assert RetryPolicy(backoff_base=0.5).delay(2) == 2.0


@pytest.mark.asyncio
async def test_failure_stops_the_pipeline_and_reverts_completed_steps():
    log = []
    first = Recorder("first", log)
    broken = Recorder("broken", log, fail_times=5)
    after = Recorder("after", log)
    results = await Pipeline("t-fail", [first, broken, after]).run(_ctx())
    assert [r.status for r in results] == ["success", "failed"]
    assert "after" not in log and first.reverted and not broken.reverted


@pytest.mark.asyncio
async def test_parallel_group_runs_every_handler():
    log = []
    results = await Pipeline(
        "t-par", [Parallel(Recorder("x", log), Recorder("y", log)), Recorder("z", log)]
    ).run(_ctx())
    assert sorted(log[:2]) == ["x", "y"] and log[2] == "z"
    assert len(results) == 3 and all(r.status == "success" for r in results)


@pytest.mark.asyncio
async def test_failed_parallel_handler_is_recorded_and_the_pipeline_goes_on():
    # parallel handlers are best-effort side effects (audit, WebSocket): one
    # failing must not revert earlier steps nor stop the notifications after it
    log = []
    ok = Recorder("ok", log)
    after = Recorder("after", log)
    results = await Pipeline(
        "t-parfail",
        [ok, Parallel(Recorder("p1", log), Recorder("p2", log, fail_times=1)), after],
    ).run(_ctx())
    statuses = {r.handler_name: r.status for r in results}
    assert statuses == {
        "ok": "success",
        "p1": "success",
        "p2": "failed",
        "after": "success",
    }
    assert log[-1] == "after" and not ok.reverted


def test_registry_and_task_pipeline():
    assert pl.get_pipeline("t-order") is not None
    import app.events.sprint_events  # noqa: F401  (registers its pipeline)
    import app.events.task_events  # noqa: F401

    assert {"task_events", "sprint_events"} <= set(pl.get_all_pipelines())
