"""
The user's own day for the assistants: deadlines are shown and set as dates in
the user's time zone (the browser sends it), like the task screens do.
"""

from datetime import date, datetime, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TZ = "Asia/Ho_Chi_Minh"


def user_zone(tz: str | None) -> ZoneInfo:
    """The user's time zone, or the default one when it is missing or unknown."""
    try:
        return ZoneInfo(tz) if tz else ZoneInfo(DEFAULT_TZ)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(DEFAULT_TZ)


def local_day(value: datetime | None, tz: str | None) -> str:
    """A deadline as the user's date with the year (YYYY-MM-DD), or 'none'.

    "02/01" alone made the model guess the year; a UTC date could be a day off.
    """
    if value is None:
        return "none"
    return value.astimezone(user_zone(tz)).date().isoformat()


def deadline_from_day(day: date, tz: str | None) -> datetime:
    """The end of that day in the user's time zone, as the task form stores it
    (a deadline is met until the day is over)."""
    return datetime.combine(day, time(23, 59, 59), tzinfo=user_zone(tz))
