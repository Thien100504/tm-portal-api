"""Access tokens in URLs never reach the logs."""

import logging

from app.logging_config import RedactUrlTokens, setup_logging

JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1In0.c2lnbmF0dXJl"


def _record(msg, *args, name="uvicorn.error"):
    return logging.LogRecord(name, logging.INFO, __file__, 1, msg, args, None)


def test_the_websocket_token_is_redacted():
    # the line uvicorn writes when a WebSocket is accepted
    record = _record(
        '%s - "WebSocket %s" [accepted]',
        "172.18.0.10:60728",
        f"/ws/projects/p1?token={JWT}",
    )
    RedactUrlTokens().filter(record)
    line = record.getMessage()
    assert JWT not in line
    assert (
        line
        == '172.18.0.10:60728 - "WebSocket /ws/projects/p1?token=[redacted]" [accepted]'
    )


def test_other_parameters_and_lines_are_kept():
    record = _record("GET /x?view=board&access_token=abc&page=2")
    RedactUrlTokens().filter(record)
    assert record.getMessage() == "GET /x?view=board&access_token=[redacted]&page=2"
    plain = _record("token rotation done")
    RedactUrlTokens().filter(plain)
    assert plain.getMessage() == "token rotation done"


def test_setup_puts_the_filter_on_uvicorn_loggers_once():
    setup_logging()
    setup_logging()
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        filters = logging.getLogger(name).filters
        assert sum(isinstance(f, RedactUrlTokens) for f in filters) == 1
    root_handler = logging.getLogger().handlers[0]
    assert any(isinstance(f, RedactUrlTokens) for f in root_handler.filters)
