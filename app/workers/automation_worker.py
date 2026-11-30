"""
Automation worker: fires the time-based automation triggers.

Rules for task events (created, status changed, assigned, priority changed,
unblocked) run inside the API request (app/modules/tasks/status.py and the task
router). This worker used to consume the published task events and run those
rules a second time, and unblocked dependent tasks once per notified person,
so it no longer consumes events. Its job is what no event can trigger: every
SCAN_INTERVAL seconds it fires task.due_soon / task.overdue / task.stale and
sends deadline reminders (app/modules/automation/time_triggers.py), and deletes
for good the projects left in the trash for TRASH_DAYS days.

This worker runs as a separate process.
"""

import asyncio
import logging
import os
import signal

import pika

from app.config import get_settings
from app.database import AsyncSessionLocal
from app.events.pipeline import purge_old_executions
from app.events import outbox
from app.events.publisher import flush_outbox
from app.workers.heartbeat import beat
from app.logging_config import setup_logging
from app.modules.automation.time_triggers import scan_time_triggers
from app.modules.projects.manager import TRASH_DAYS, project_manager

setup_logging(service_name="automation_worker", level="INFO")
logger = logging.getLogger("automation_worker")

SCAN_INTERVAL = int(os.environ.get("AUTOMATION_SCAN_SECONDS", "300"))
# audit records of the event pipeline are kept this many days
PIPELINE_RETENTION_DAYS = int(os.environ.get("PIPELINE_RETENTION_DAYS", "30"))
# The queue this worker used to consume; nobody reads it any more
LEGACY_QUEUE = "automation_queue"

_stop = asyncio.Event()


def _delete_legacy_queue() -> None:
    """Without a consumer the old queue would keep collecting every task event."""
    try:
        connection = pika.BlockingConnection(
            pika.URLParameters(get_settings().RABBITMQ_URL)
        )
        try:
            connection.channel().queue_delete(queue=LEGACY_QUEUE)
            logger.info("Removed the legacy %s queue", LEGACY_QUEUE)
        finally:
            connection.close()
    except Exception as exc:
        logger.warning("Could not remove the legacy %s queue: %s", LEGACY_QUEUE, exc)


async def scan_once() -> dict[str, int]:
    # events waiting in the outbox table (RabbitMQ down, worker.notify not
    # started, or an API process stopped right after its commit)
    await outbox.dispatch()
    # the Redis outbox of versions before 1.0.20 (drained, no longer written)
    await asyncio.to_thread(flush_outbox)
    async with AsyncSessionLocal() as db:
        fired = await scan_time_triggers(db)
    async with AsyncSessionLocal() as db:
        removed = await purge_old_executions(db, PIPELINE_RETENTION_DAYS)
    if removed:
        logger.info(
            "Removed %s pipeline execution record(s) older than %s days",
            removed,
            PIPELINE_RETENTION_DAYS,
        )
    # projects in the trash for more than TRASH_DAYS days are deleted for good
    async with AsyncSessionLocal() as db:
        purged = await project_manager.purge_expired_trash(db)
    if purged:
        logger.info(
            "🗑️ Deleted %s project(s) left in the trash for %s days", purged, TRASH_DAYS
        )
    return fired


async def run() -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _stop.set)
        except NotImplementedError:  # Windows dev machines
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(_stop.set))
    logger.info("⏳ Automation worker ready: scanning every %s s", SCAN_INTERVAL)
    while not _stop.is_set():
        try:
            fired = await scan_once()
            beat()  # only after a scan that worked
            if any(fired.values()):
                logger.info("⚡ Time triggers fired: %s", fired)
        except Exception:
            logger.exception("❌ Time trigger scan failed")
        try:
            await asyncio.wait_for(_stop.wait(), timeout=SCAN_INTERVAL)
        except TimeoutError:
            pass


def main() -> None:
    logger.info("🚀 Automation worker starting...")
    _delete_legacy_queue()
    asyncio.run(run())


if __name__ == "__main__":
    main()
