"""Worker liveness: a heartbeat file the container healthcheck reads."""

import asyncio
import subprocess
import sys
from unittest.mock import AsyncMock, patch

import pytest

from app.workers import automation_worker, heartbeat


@pytest.fixture
def beat_file(tmp_path, monkeypatch):
    path = tmp_path / "heartbeat"
    monkeypatch.setattr(heartbeat, "HEARTBEAT_FILE", path)
    return path


def test_fresh_only_after_a_recent_beat(beat_file):
    assert not heartbeat.is_fresh(60)  # never beaten
    heartbeat.beat()
    mtime = beat_file.stat().st_mtime
    assert heartbeat.is_fresh(60, now=mtime + 30)
    assert not heartbeat.is_fresh(60, now=mtime + 61)


def test_healthcheck_command_exit_code(tmp_path):
    path = tmp_path / "hb"
    env = {"WORKER_HEARTBEAT_FILE": str(path), "PATH": ""}
    cmd = [sys.executable, "-m", "app.workers.heartbeat", "60"]
    assert subprocess.run(cmd, env=env).returncode == 1
    path.touch()
    assert subprocess.run(cmd, env=env).returncode == 0


async def _one_loop(scan):
    # the module's stop event belongs to the first loop that awaited it
    automation_worker._stop = asyncio.Event()
    with (
        patch.object(automation_worker, "scan_once", scan),
        patch.object(automation_worker, "SCAN_INTERVAL", 0.01),
    ):
        task = asyncio.create_task(automation_worker.run())
        await asyncio.sleep(0.05)
        automation_worker._stop.set()
        await task


@pytest.mark.asyncio
async def test_automation_worker_beats_after_a_scan_that_worked(beat_file):
    await _one_loop(AsyncMock(return_value={}))
    assert beat_file.exists()


@pytest.mark.asyncio
async def test_failing_scans_do_not_beat(beat_file):
    await _one_loop(AsyncMock(side_effect=RuntimeError("database down")))
    assert not beat_file.exists()
