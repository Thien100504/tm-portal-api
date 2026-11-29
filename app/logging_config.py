"""
Structured JSON Logging Configuration.

Provides:
  - JSON formatter for production (ELK/Grafana Loki compatible)
  - Correlation ID injection via ContextVar
  - Unified setup for API server and workers
"""

import json
import logging
import re
import sys
from contextvars import ContextVar
from typing import Any

correlation_id_var: ContextVar[str] = ContextVar("correlation_id", default="-")

# Tokens passed in a URL: the WebSocket endpoints take the access token as
# ?token=, and uvicorn logs every WebSocket URL with its query string
_URL_SECRETS = re.compile(r"([?&](?:token|access_token)=)[^&\s\"']+", re.IGNORECASE)


class RedactUrlTokens(logging.Filter):
    """Replaces tokens in URLs with [redacted] before a line is written."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True  # a malformed record is left to the handler
        redacted = _URL_SECRETS.sub(r"\1[redacted]", message)
        if redacted != message:
            record.msg, record.args = redacted, ()
        return True


class JSONFormatter(logging.Formatter):
    """Outputs each log record as a single JSON line."""

    def format(self, record: logging.LogRecord) -> str:
        log_entry: dict[str, Any] = {
            "timestamp": self.formatTime(record, self.datefmt),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "correlation_id": correlation_id_var.get("-"),
        }

        if record.exc_info and record.exc_info[0] is not None:
            log_entry["exception"] = self.formatException(record.exc_info)

        for key in (
            "method",
            "path",
            "status_code",
            "duration_ms",
            "user_id",
            "service",
        ):
            val = getattr(record, key, None)
            if val is not None:
                log_entry[key] = val

        return json.dumps(log_entry, default=str, ensure_ascii=False)


def setup_logging(
    service_name: str = "portal-api",
    level: str = "INFO",
    json_output: bool = True,
) -> None:
    """Configure root logger for the given service."""
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    root.handlers.clear()

    handler = logging.StreamHandler(sys.stdout)

    if json_output:
        handler.setFormatter(JSONFormatter(datefmt="%Y-%m-%dT%H:%M:%S"))
    else:
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s | %(levelname)-8s | %(name)s | [%(correlation_id)s] %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
                defaults={"correlation_id": "-"},
            )
        )

    handler.addFilter(RedactUrlTokens())
    root.addHandler(handler)

    # uvicorn writes through its own handlers (logger filters only see records
    # logged on that logger itself, so each one gets the filter)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        if not any(isinstance(f, RedactUrlTokens) for f in logger.filters):
            logger.addFilter(RedactUrlTokens())

    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("pika").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
