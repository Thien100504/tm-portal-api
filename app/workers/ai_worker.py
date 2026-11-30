"""
AI Worker - consumes AI jobs from RabbitMQ.

Uses pika (NOT Celery) to receive messages from ai_queue.
This worker runs as a separate process.

How to run:
    python -m app.workers.ai_worker
"""

import asyncio
import json
import logging
import signal
import uuid
from typing import Any

import pika
from pika.adapters.blocking_connection import BlockingChannel
from pika.spec import Basic, BasicProperties
from sqlalchemy import func, select

from app.config import get_settings
from app.core.redis import redis_client
from app.database import AsyncSessionLocal
from app.logging_config import correlation_id_var, setup_logging
from app.models.task import Task
from app.modules.ai import service as ai_service
from app.workers.heartbeat import beat
from app.events import outbox

# Module-level event loop reference – assigned in main() before use
_worker_loop: asyncio.AbstractEventLoop | None = None
_running: bool = True

setup_logging(service_name="ai_worker", level="INFO")
logger = logging.getLogger("ai_worker")

settings = get_settings()

from datetime import UTC

from app.models.ai import AIMetric
from app.modules.ai import llm

_client = None


def _llm_client():
    """Created on first use: importing the worker (tests, tooling) must not need
    an AI key; the worker itself only runs when one is configured."""
    global _client
    if _client is None:
        _client = llm.sync_client()
    return _client


MODEL_NAME = llm.task_model()


async def _record_metric(
    feature: str,
    project_id: str,
    task_id: str,
    actor_id: str,
    model_used: str,
    response_time_ms: int,
    output_data: dict,
    status: str = "generated",
    input_tokens: int | None = None,
    output_tokens: int | None = None,
) -> str | None:
    """Record AI metric and return metric ID for frontend feedback tracking."""
    try:
        async with AsyncSessionLocal() as db:
            metric = AIMetric(
                project_id=uuid.UUID(project_id),
                task_id=uuid.UUID(task_id) if task_id else None,
                user_id=uuid.UUID(actor_id) if actor_id else None,
                feature=feature,
                model_used=model_used,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                response_time_ms=response_time_ms,
                output_data=output_data,
                status=status,
                correlation_id=correlation_id_var.get("-"),
            )
            db.add(metric)
            await db.commit()
            return str(metric.id)
    except Exception as e:
        logger.warning("Failed to record AI metric: %s", e)
        return None


async def notify_clients(project_id: str, actor_id: str, ai_result: dict | None = None):
    # the shared pool of this worker's event loop, not a new connection per call
    client = redis_client(decode=True)
    channel = f"ws:projects:{project_id}"
    payload: dict[str, object] = {"action": "invalidate", "entity": "tasks"}
    if ai_result:
        payload["ai_result"] = ai_result
    await client.publish(channel, json.dumps(payload))


MAX_AI_SUBTASKS = 10
FIBONACCI_POINTS = {1, 2, 3, 5, 8, 13, 21}


async def process_ai_breakdown(payload: dict):
    task_id = payload.get("task_id")
    title = payload.get("title")
    description = payload.get("description", "")
    project_id = payload.get("project_id")
    actor_id = payload.get("actor_id")

    # Anti-duplication: Redis lock per task (60s TTL), on the shared pool
    r = redis_client()
    lock_key = f"ai_breakdown_lock:{task_id}"
    acquired = await r.set(lock_key, "1", ex=60, nx=True)
    if not acquired:
        logger.info(f"Skipping duplicate AI breakdown for task {task_id} (lock held)")
        return

    try:
        await _do_ai_breakdown(task_id, title, description, project_id, actor_id)
    finally:
        await r.delete(lock_key)


async def _do_ai_breakdown(task_id, title, description, project_id, actor_id):
    prompt = f"""
You are an expert project manager. I have a task titled "{title}" with the following description:
"{description}"

Please break down this task into 3 to 5 logical subtasks.
Return ONLY a valid JSON array of objects, where each object has a single key "title" containing the subtask title (in the same language as the original task).
Example:
[
  {{"title": "Subtask 1"}},
  {{"title": "Subtask 2"}}
]
"""
    import time as _time

    logger.info(f"Generating breakdown for task {task_id}")
    t0 = _time.monotonic()
    response = _llm_client().chat.completions.create(
        model=MODEL_NAME,
        messages=[{"role": "user", "content": prompt}],
        temperature=0.3,
        top_p=0.8,
        max_tokens=llm.max_tokens(),
        **llm.task_options(),
    )
    elapsed_ms = int((_time.monotonic() - t0) * 1000)
    content = response.choices[0].message.content or ""
    usage = response.usage
    llm.warn_if_truncated(response.choices[0].finish_reason, "breakdown")

    try:
        subtasks_data = llm.parse_json(content)
    except Exception as e:
        logger.error(f"Failed to parse LLM JSON: {content!r}")
        raise e
    if isinstance(subtasks_data, dict):
        subtasks_data = subtasks_data.get("subtasks", [])
    if not isinstance(subtasks_data, list):
        raise ValueError("AI breakdown did not return a list")
    titles = []
    for item in subtasks_data[:MAX_AI_SUBTASKS]:
        raw = item.get("title") if isinstance(item, dict) else item
        title = str(raw).strip()[:255] if raw is not None else ""
        if title:
            titles.append(title)

    async with AsyncSessionLocal() as db:
        from datetime import datetime

        from sqlalchemy import update

        actor_uuid = uuid.UUID(actor_id) if actor_id else None

        # The parent decides the project and sprint; a deleted parent stops the job
        parent_task = await db.get(Task, uuid.UUID(task_id))
        if not parent_task or parent_task.is_deleted:
            logger.warning("AI breakdown skipped: task %s no longer exists", task_id)
            return None
        parent_project_id = parent_task.project_id
        parent_sprint_id = parent_task.sprint_id

        auto_assignee_id = await ai_service.breakdown_assignee(
            db, parent_task, actor_uuid
        )

        # Replace only the subtasks an earlier AI breakdown created that are still
        # "todo"; subtasks written by people are kept
        previous = await db.execute(
            select(AIMetric.output_data).where(
                AIMetric.feature == "breakdown",
                AIMetric.task_id == parent_task.id,
            )
        )
        old_ids = [
            uuid.UUID(i)
            for data in previous.scalars()
            for i in ((data or {}).get("created_ids") or [])
        ]
        if old_ids:
            await db.execute(
                update(Task)
                .where(
                    Task.id.in_(old_ids),
                    Task.parent_task_id == parent_task.id,
                    Task.status == "todo",
                    Task.is_deleted.is_(False),
                )
                .values(
                    is_deleted=True,
                    deleted_at=datetime.now(UTC),
                    deleted_by=actor_uuid,
                )
            )
            await db.flush()

        max_pos_query = select(func.max(Task.position)).where(
            Task.project_id == parent_project_id,
            Task.status == "todo",
            Task.is_deleted.is_(False),
        )
        max_pos = (await db.execute(max_pos_query)).scalar() or 0

        created_task_ids = []
        for i, title in enumerate(titles):
            new_task = Task(
                project_id=parent_project_id,
                parent_task_id=parent_task.id,
                workspace_id=parent_task.workspace_id,
                sprint_id=parent_sprint_id,
                title=title,
                status="todo",
                priority="medium",
                position=max_pos + i + 1,
                created_by=uuid.UUID(actor_id) if actor_id else None,
                assignee_id=auto_assignee_id,
            )
            db.add(new_task)
            await db.flush()
            created_task_ids.append(str(new_task.id))
            # task.created in the same transaction as the subtask (outbox)
            outbox.enqueue(
                db,
                "task.created",
                {
                    "task_id": str(new_task.id),
                    "project_id": project_id,
                    "actor_id": actor_id,
                    "source": "ai_breakdown",
                },
            )
        await db.commit()
    # this loop only runs while a message is handled: publish now, not later
    await outbox.kick()

    metric_id = await _record_metric(
        feature="breakdown",
        project_id=project_id,
        task_id=task_id,
        actor_id=actor_id,
        model_used=MODEL_NAME,
        response_time_ms=elapsed_ms,
        output_data={
            "subtasks": titles,
            "count": len(titles),
            "created_ids": created_task_ids,
        },
        input_tokens=usage.prompt_tokens if usage else None,
        output_tokens=usage.completion_tokens if usage else None,
    )
    await notify_clients(
        project_id,
        actor_id,
        ai_result={
            "feature": "breakdown",
            "metric_id": metric_id,
            "task_id": task_id,
            "count": len(titles),
        },
    )


async def process_ai_estimate(payload: dict):
    task_id: str = payload.get("task_id") or ""
    title: str = payload.get("title") or ""
    description: str = payload.get("description") or ""
    project_id: str = payload.get("project_id") or ""
    actor_id: str = payload.get("actor_id") or ""

    prompt = f"""
You are an expert Agile project manager. I have a task titled "{title}" with the following description:
"{description}"

Please estimate the complexity of this task using Agile Story Points (Fibonacci sequence: 1, 2, 3, 5, 8, 13, 21).
Return ONLY a valid JSON object with a single key "story_points" containing the integer Fibonacci number.
Example:
{{"story_points": 5}}
"""
    import time as _time

    logger.info(f"Generating estimate for task {task_id}")
    t0 = _time.monotonic()
    response = _llm_client().chat.completions.create(
        model=MODEL_NAME,
        messages=[{"role": "user", "content": prompt}],
        temperature=0.3,
        top_p=0.8,
        max_tokens=llm.max_tokens(),
        **llm.task_options(),
    )
    elapsed_ms = int((_time.monotonic() - t0) * 1000)
    content = response.choices[0].message.content or ""
    usage = response.usage
    llm.warn_if_truncated(response.choices[0].finish_reason, "estimate")

    try:
        data = llm.parse_json(content)
        story_points = int(data.get("story_points", 0))
    except Exception as e:
        logger.error(f"Failed to parse LLM JSON: {content!r}")
        raise e
    if story_points not in FIBONACCI_POINTS:
        raise ValueError(f"AI estimate is not a Fibonacci number: {story_points}")

    async with AsyncSessionLocal() as db:
        task = await db.get(Task, uuid.UUID(task_id))
        if task and not task.is_deleted:
            task.story_points = story_points
            await db.commit()

    metric_id = await _record_metric(
        feature="estimate",
        project_id=project_id,
        task_id=task_id,
        actor_id=actor_id,
        model_used=MODEL_NAME,
        response_time_ms=elapsed_ms,
        output_data={"story_points": story_points},
        input_tokens=usage.prompt_tokens if usage else None,
        output_tokens=usage.completion_tokens if usage else None,
    )
    await notify_clients(
        project_id,
        actor_id,
        ai_result={
            "feature": "estimate",
            "metric_id": metric_id,
            "task_id": task_id,
            "story_points": story_points,
        },
    )


# A job that failed is not lost (it used to be nacked without requeue, i.e.
# dropped): a temporary failure (model timeout, network, database) waits in a
# retry queue and comes back to ai_queue when its TTL expires; after the last
# retry, or a permanent failure (an answer the job cannot use), it is kept in
# ai_queue.dead with the reason. ai_queue itself is declared as before: RabbitMQ
# refuses to redeclare an existing queue with other arguments.
QUEUE = "ai_queue"
DEAD_QUEUE = f"{QUEUE}.dead"
RETRY_DELAYS = [30, 120]  # seconds
JOBS = {
    "task.ai.breakdown": "process_ai_breakdown",
    "task.ai.estimate": "process_ai_estimate",
}


def _retry_queues() -> list[tuple[str, int]]:
    return [(f"{QUEUE}.retry.{i + 1}", delay) for i, delay in enumerate(RETRY_DELAYS)]


def declare_failure_queues(channel: BlockingChannel) -> None:
    for name, delay in _retry_queues():
        channel.queue_declare(
            queue=name,
            durable=True,
            arguments={
                "x-message-ttl": delay * 1000,
                "x-dead-letter-exchange": "",
                "x-dead-letter-routing-key": QUEUE,
            },
        )
    channel.queue_declare(queue=DEAD_QUEUE, durable=True)


def _republish(
    channel: BlockingChannel, queue: str, body: bytes, headers: dict
) -> None:
    channel.basic_publish(
        exchange="",
        routing_key=queue,
        body=body,
        properties=BasicProperties(
            content_type="application/json", delivery_mode=2, headers=headers
        ),
    )


def on_message(
    channel: BlockingChannel,
    method: Basic.Deliver,
    properties: BasicProperties,
    body: bytes,
) -> None:
    headers = dict(getattr(properties, "headers", None) or {})
    # a job back from a retry queue arrives with routing key "ai_queue"
    routing_key = headers.get("x-routing-key") or method.routing_key
    attempt = int(headers.get("x-attempt", 0))
    base = {**headers, "x-routing-key": routing_key}
    try:
        try:
            payload: dict[str, Any] = json.loads(body)
        except json.JSONDecodeError:
            logger.error("❌ Could not parse JSON: %s", body)
            _republish(channel, DEAD_QUEUE, body, {**base, "x-reason": "invalid JSON"})
            channel.basic_ack(delivery_tag=method.delivery_tag)
            return

        cid = payload.pop(
            "correlation_id", getattr(properties, "correlation_id", None) or "-"
        )
        correlation_id_var.set(cid)
        logger.info(
            "📥 AI message received | routing_key=%s cid=%s attempt=%d",
            routing_key,
            cid,
            attempt,
        )
        try:
            assert _worker_loop is not None, "Event loop not initialized"
            job = JOBS.get(routing_key)
            if job:
                _worker_loop.run_until_complete(globals()[job](payload))
            logger.info("✅ Processed | delivery_tag=%s", method.delivery_tag)
        except ValueError as exc:
            # an answer the job cannot use: trying again gives the same result
            logger.error("❌ AI job failed for good: %s", exc)
            _republish(
                channel,
                DEAD_QUEUE,
                body,
                {**base, "x-attempt": attempt, "x-reason": str(exc)[:500]},
            )
        except Exception as exc:
            retries = _retry_queues()
            if attempt < len(retries):
                queue, delay = retries[attempt]
                logger.warning("⏳ AI job failed (%s), retrying in %ds", exc, delay)
                _republish(channel, queue, body, {**base, "x-attempt": attempt + 1})
            else:
                logger.exception("❌ AI job failed after %d retries", attempt)
                _republish(
                    channel,
                    DEAD_QUEUE,
                    body,
                    {
                        **base,
                        "x-attempt": attempt,
                        "x-reason": f"{type(exc).__name__}: {exc}"[:500],
                    },
                )
        channel.basic_ack(delivery_tag=method.delivery_tag)
    except Exception:
        # could not even park it (channel broken): RabbitMQ keeps it for later
        logger.exception("❌ Could not acknowledge or park the job; it is requeued")
        channel.basic_nack(delivery_tag=method.delivery_tag, requeue=True)


def _shutdown_handler(signum: int, frame: Any) -> None:
    """Handle shutdown signals gracefully."""
    global _running
    logger.info("🛑 Shutdown signal received (signal=%s), stopping...", signum)
    _running = False


def main() -> None:
    """Start the AI worker consumer."""
    global _running

    settings = get_settings()

    # Register signal handlers for a graceful shutdown
    signal.signal(signal.SIGINT, _shutdown_handler)
    signal.signal(signal.SIGTERM, _shutdown_handler)

    # Create a global event loop for all async DB operations
    global _worker_loop
    _worker_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(_worker_loop)

    logger.info("🚀 AI Worker starting...")

    # Connect to RabbitMQ
    connection_params = pika.URLParameters(settings.RABBITMQ_URL)
    connection = pika.BlockingConnection(connection_params)
    channel = connection.channel()

    # Declare the exchange (idempotent, safe if it exists)
    channel.exchange_declare(
        exchange="task_manager", exchange_type="topic", durable=True
    )

    # Declare the queue (as before), then its retry and dead-letter queues
    channel.queue_declare(queue=QUEUE, durable=True)
    declare_failure_queues(channel)

    # Prefetch: process one message at a time
    channel.basic_qos(prefetch_count=1)

    # Register the consumer
    channel.queue_bind(
        exchange="task_manager", queue="ai_queue", routing_key="task.ai.*"
    )
    channel.basic_consume(
        queue="ai_queue",
        on_message_callback=on_message,
        auto_ack=False,
    )

    logger.info("⏳ AI Worker ready, waiting for messages on ai_queue...")

    try:
        while _running:
            # Process events with a timeout so that _running is checked
            connection.process_data_events(time_limit=1)
            beat()
    except Exception as exc:
        logger.exception("❌ AI Worker error: %s", exc)
    finally:
        logger.info("🛑 Closing the connection...")
        try:
            connection.close()
        except Exception:
            pass
        logger.info("👋 AI Worker stopped.")


if __name__ == "__main__":
    main()
