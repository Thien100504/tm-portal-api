"""Fixes for the CodeQL alerts: log injection, stack trace exposure, partial SSRF."""

import uuid
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import BaseModel, ValidationError

from app.core.log_safe import one_line
from app.modules.ai.tools.common import _invalid_reason
from app.modules.notifications import service as notif_svc


def test_one_line_keeps_a_log_entry_on_one_line():
    assert one_line("abc\r\nINFO forged entry") == "abc\\r\\nINFO forged entry"
    assert one_line(uuid.UUID(int=1)) == "00000000-0000-0000-0000-000000000001"
    assert one_line(None) == "None"


class _Task(BaseModel):
    title: str
    deadline: date


def test_invalid_reason_names_the_fields_not_the_exception_text():
    with pytest.raises(ValidationError) as exc:
        _Task(title=None, deadline="secret-internal-value")
    reason = _invalid_reason(exc.value)
    assert "title" in reason and "deadline" in reason
    # neither the input nor pydantic's message text reaches the reply
    assert "secret-internal-value" not in reason
    assert "validation error" not in reason


def test_invalid_reason_of_a_plain_value_error_is_generic():
    reason = _invalid_reason(ValueError("Invalid isoformat string: '/etc/passwd'"))
    assert reason == "a value has the wrong format"


@pytest.mark.asyncio
async def test_mark_read_only_puts_a_uuid_in_the_url():
    client = MagicMock()
    client.patch = AsyncMock(return_value=MagicMock(status_code=200))
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    nid, uid = uuid.uuid4(), uuid.uuid4()
    with patch.object(notif_svc.httpx, "AsyncClient", return_value=client):
        assert await notif_svc.mark_read(None, nid, uid) is True
        url = client.patch.call_args.args[0]
        assert url.endswith(f"/notifications/{nid}/read")

        # a caller passing something else never reaches the request
        client.patch.reset_mock()
        assert await notif_svc.mark_read(None, "../internal/x?", uid) is False
        client.patch.assert_not_called()
