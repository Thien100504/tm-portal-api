"""The assistants are told the current date and time in the user's time zone."""

from datetime import UTC, datetime

import pytest

from app.modules.ai.schemas import ChatMessageInput
from app.modules.ai.service import DEFAULT_TZ, now_rule

# Sunday 29 Nov 2026, 18:30 UTC = Monday 30 Nov 01:30 in Vietnam
NOW = datetime(2026, 11, 29, 18, 30, tzinfo=UTC)


def test_weekday_and_date_in_the_users_zone():
    rule = now_rule("Asia/Ho_Chi_Minh", NOW)
    assert rule.startswith("NOW: Monday (Thứ Hai), 2026-11-30 01:30")
    assert "Asia/Ho_Chi_Minh (UTC+07:00)" in rule


def test_another_zone_can_be_another_day():
    rule = now_rule("America/New_York", NOW)
    assert rule.startswith("NOW: Sunday (Chủ nhật), 2026-11-29 13:30")
    assert "(UTC-05:00)" in rule


@pytest.mark.parametrize("tz", [None, "", "Mars/Olympus", "../../etc/passwd", "Asia/"])
def test_missing_or_unknown_zone_falls_back(tz):
    rule = now_rule(tz, NOW)
    assert f"{DEFAULT_TZ} (UTC+07:00)" in rule
    assert "2026-11-30 01:30" in rule


def test_without_a_time_uses_the_clock():
    rule = now_rule("UTC")
    assert datetime.now(UTC).strftime("%Y-%m-%d") in rule


def test_chat_input_time_zone_is_optional_and_bounded():
    assert ChatMessageInput(content="hi").tz is None
    assert ChatMessageInput(content="hi", tz="Asia/Tokyo").tz == "Asia/Tokyo"
    with pytest.raises(ValueError):
        ChatMessageInput(content="hi", tz="x" * 65)
