"""
Liveness for the workers, which serve no HTTP: each one touches a file after
every piece of work done (a time-trigger scan, a turn of the AI consumer loop),
and the container healthcheck fails when that file gets too old.

    healthcheck: python -m app.workers.heartbeat 900   # healthy if beat < 900 s ago

A worker whose scans keep failing, or whose loop is stuck (a hung call), stops
beating and turns unhealthy; one that crashes exits and is restarted by Docker.
"""

import os
import sys
import time
from pathlib import Path

HEARTBEAT_FILE = Path(os.environ.get("WORKER_HEARTBEAT_FILE", "/tmp/worker-heartbeat"))


def beat() -> None:
    """Record that the worker is alive and working."""
    try:
        HEARTBEAT_FILE.touch()
    except OSError:
        pass  # liveness must never break the work itself


def is_fresh(max_age_seconds: float, now: float | None = None) -> bool:
    try:
        age = (now if now is not None else time.time()) - HEARTBEAT_FILE.stat().st_mtime
    except OSError:
        return False
    return age <= max_age_seconds


if __name__ == "__main__":
    sys.exit(0 if is_fresh(float(sys.argv[1])) else 1)
