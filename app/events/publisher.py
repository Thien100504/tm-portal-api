"""
Event Publisher - sends events to RabbitMQ.

Uses the 'task_manager' topic exchange to route events
to the matching consumers by routing_key.

Delivery: the channel uses publisher confirms and every message is mandatory, so
a publish only counts when the broker has stored it in at least one queue.
Events are not published from here directly: they are written to the
event_outbox table in the transaction of the change (app.events.outbox), which
calls publish_once() after the commit and deletes the row once confirmed.

The Redis list "events:outbox" of the previous versions is only drained now
(flush_outbox, called by automation-worker), so nothing queued there before an
upgrade is lost.
"""

import json
import logging
import threading
from typing import Any

import pika
from pika.exceptions import AMQPConnectionError, UnroutableError

from app.config import get_settings
from app.logging_config import correlation_id_var

logger = logging.getLogger(__name__)

EXCHANGE_NAME = "task_manager"
EXCHANGE_TYPE = "topic"
OUTBOX_KEY = "events:outbox"


class EventPublisher:
    """
    Publishes events to the RabbitMQ topic exchange.

    Usage:
        publisher = EventPublisher()
        publisher.publish("task.created", {"task_id": "...", "title": "..."})
        publisher.close()

    Or as a context manager:
        with EventPublisher() as publisher:
            publisher.publish("task.created", payload)
    """

    def __init__(self) -> None:
        """Create the publisher and connect to RabbitMQ."""
        self._settings = get_settings()
        self._connection: pika.BlockingConnection | None = None
        self._channel: pika.adapters.blocking_connection.BlockingChannel | None = None

    def _connect(self) -> None:
        """Open the connection and declare the exchange if needed."""
        if self._connection is not None and self._connection.is_open:
            return

        try:
            params = pika.URLParameters(self._settings.RABBITMQ_URL)
            self._connection = pika.BlockingConnection(params)
            self._channel = self._connection.channel()

            # Declare the topic exchange (idempotent)
            self._channel.exchange_declare(
                exchange=EXCHANGE_NAME,
                exchange_type=EXCHANGE_TYPE,
                durable=True,
            )
            # the broker acknowledges every message (NackError / UnroutableError
            # are raised by basic_publish otherwise)
            self._channel.confirm_delivery()
            logger.info("✅ Connected to RabbitMQ exchange '%s'", EXCHANGE_NAME)
        except AMQPConnectionError as exc:
            logger.error("❌ Could not connect to RabbitMQ: %s", exc)
            raise

    def publish(self, routing_key: str, payload: dict[str, Any]) -> None:
        """
        Publish an event to RabbitMQ.

        Args:
            routing_key: Routing key (e.g. "task.created", "task.updated")
            payload: Event data as a dict, serialized to JSON
        """
        self._connect()

        payload_to_send = dict(payload)
        if "event" not in payload_to_send:
            payload_to_send["event"] = routing_key

        # an outbox event keeps the correlation id of the request that made it
        cid = payload_to_send.get("correlation_id") or correlation_id_var.get("-")
        if cid != "-":
            payload_to_send["correlation_id"] = cid

        message_body = json.dumps(payload_to_send, default=str, ensure_ascii=False)

        if self._channel is None:
            raise RuntimeError("Channel is not initialized")

        self._channel.basic_publish(
            exchange=EXCHANGE_NAME,
            routing_key=routing_key,
            mandatory=True,
            body=message_body.encode("utf-8"),
            properties=pika.BasicProperties(
                content_type="application/json",
                delivery_mode=2,
                correlation_id=cid,
            ),
        )
        logger.info(
            "📤 Event published | exchange=%s | routing_key=%s",
            EXCHANGE_NAME,
            routing_key,
        )

    def close(self) -> None:
        """Close the RabbitMQ connection."""
        if self._connection and self._connection.is_open:
            self._connection.close()
            logger.info("🔌 RabbitMQ connection closed")

    def __enter__(self) -> "EventPublisher":
        """Context manager support."""
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Close the connection when leaving the context."""
        self.close()


_sync_redis = None


def _redis():
    """One synchronous client (thread-safe, pooled) for the outbox."""
    global _sync_redis
    if _sync_redis is None:
        import redis

        _sync_redis = redis.Redis.from_url(get_settings().REDIS_URL, socket_timeout=3)
    return _sync_redis


# One RabbitMQ connection per process, opened on first use and kept: opening a
# BlockingConnection (TCP + AMQP handshake + confirm mode) for every event was
# the slow part of publishing. pika's BlockingConnection must not be used by two
# threads at once and publishes run in the threadpool, hence the lock; a broken
# connection is dropped and the next attempt opens a new one.
_shared: "EventPublisher | None" = None
_shared_lock = threading.Lock()


def _publish_shared(routing_key: str, payload: dict[str, Any]) -> None:
    global _shared
    with _shared_lock:
        if (
            _shared is None
            or _shared._connection is None
            or not _shared._connection.is_open
        ):
            _shared = EventPublisher()
        try:
            # answer heartbeats that arrived while the connection was idle
            if _shared._connection is not None and _shared._connection.is_open:
                _shared._connection.process_data_events(time_limit=0)
            _shared.publish(routing_key, payload)
        except UnroutableError:
            raise  # the connection is fine: nothing is bound to this key
        except Exception:
            try:
                _shared.close()
            except Exception:
                pass
            _shared = None
            raise


def publish_once(routing_key: str, payload: dict[str, Any]) -> str | None:
    """One confirmed publish. None when the broker stored the event, else why
    not ("unroutable: ..." when no queue is bound to the key). Never raises."""
    try:
        _publish_shared(routing_key, payload)
        return None
    except UnroutableError:
        return "unroutable: no queue bound"
    except Exception as exc:  # connection refused, nack, timeout
        return f"{type(exc).__name__}: {exc}"[:200]


def flush_outbox(limit: int = 500) -> int:
    """Publish the events left in the Redis outbox of the previous versions,
    oldest first. Stops at the first failure (the event goes back to the
    front). Returns how many were sent."""
    try:
        r = _redis()
        if not r.llen(OUTBOX_KEY):
            return 0
    except Exception:
        logger.exception("Outbox not reachable")
        return 0
    sent = 0
    try:
        with EventPublisher() as pub:
            for _ in range(limit):
                raw = r.lpop(OUTBOX_KEY)
                if raw is None:
                    break
                item = json.loads(raw)
                try:
                    pub.publish(item["routing_key"], item["payload"])
                except Exception:
                    r.lpush(OUTBOX_KEY, raw)
                    raise
                sent += 1
    except Exception as exc:
        logger.warning("Outbox flush stopped after %d event(s): %s", sent, exc)
    if sent:
        logger.info("Outbox: %d event(s) published", sent)
    return sent
