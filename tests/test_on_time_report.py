"""On-time report: the counting rules and who sees which rows."""

import uuid
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.modules.dashboard import on_time
from app.modules.dashboard.on_time import get_on_time_report, report_window, summarize

AN, BINH = uuid.uuid4(), uuid.uuid4()
# a deadline picked as 05/12 in the browser: 23:59 Vietnam time = 16:59 UTC
DUE = datetime(2026, 12, 5, 16, 59, tzinfo=UTC)


def utc(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


# ── counting rules ─────────────────────────────────────────────────────────


def test_on_time_is_judged_by_the_deadline_day_in_vietnam_time():
    rows = [
        (AN, DUE, utc(5, 15)),  # 22:00 on the 5th in Vietnam: on time
        (AN, DUE, utc(6, 1)),  # 08:00 on the 6th in Vietnam: 1 day late
        (AN, DUE, utc(8, 3)),  # the 8th: 3 days late
        (AN, None, utc(6, 1)),  # no deadline: done, not judged
    ]
    row = summarize(rows, {}, [AN])[AN]
    assert row["done"] == 4
    assert (row["on_time"], row["late"], row["no_deadline"]) == (1, 2, 1)
    assert row["avg_days_late"] == 2.0
    assert row["on_time_rate"] == 33.3


def test_a_member_with_nothing_to_judge_has_no_rate():
    stats = summarize([(AN, None, utc(1, 3))], {BINH: 2}, [AN, BINH])
    assert stats[AN]["on_time_rate"] is None and stats[AN]["avg_days_late"] is None
    assert stats[BINH] == {
        "done": 0,
        "on_time": 0,
        "late": 0,
        "no_deadline": 0,
        "on_time_rate": None,
        "avg_days_late": None,
        "overdue_now": 2,
    }


def test_rows_of_people_outside_the_report_are_ignored():
    assert summarize([(BINH, DUE, utc(5, 1))], {}, [AN])[AN]["done"] == 0


# ── period ─────────────────────────────────────────────────────────────────


def test_the_period_defaults_to_the_last_30_days():
    assert report_window(None, None, date(2026, 12, 2)) == (
        date(2026, 11, 3),
        date(2026, 12, 2),
    )


@pytest.mark.parametrize(
    "date_from, date_to",
    [(date(2026, 12, 2), date(2026, 12, 1)), (date(2025, 1, 1), date(2026, 12, 1))],
)
def test_a_reversed_or_too_long_period_is_refused(date_from, date_to):
    with pytest.raises(HTTPException) as exc:
        report_window(date_from, date_to, date(2026, 12, 2))
    assert exc.value.detail == "dashboard.invalid_range"


# ── scope ──────────────────────────────────────────────────────────────────


def _result(scalars=None, rows=None):
    result = MagicMock()
    result.scalars.return_value.all.return_value = scalars or []
    result.all.return_value = rows or []
    return result


def _user(uid, name):
    return SimpleNamespace(id=uid, full_name=name, email=f"{name}@example.com")


@pytest.mark.asyncio
async def test_a_project_manager_sees_every_member_of_the_projects_they_manage():
    project = uuid.uuid4()
    db = MagicMock()
    db.execute = AsyncMock(
        side_effect=[
            _result(scalars=[project]),  # projects managed
            _result(scalars=[AN, BINH]),  # their members
            _result(rows=[(AN, DUE, utc(5, 2)), (BINH, DUE, utc(7, 2))]),  # done
            _result(rows=[(BINH, 1)]),  # overdue now
            _result(scalars=[_user(BINH, "Bình"), _user(AN, "An")]),
        ]
    )
    report = await get_on_time_report(db, _user(AN, "An"))
    assert report.scope == "team"
    assert [
        (m.full_name, m.on_time, m.late, m.overdue_now) for m in report.members
    ] == [
        ("An", 1, 0, 0),
        ("Bình", 0, 1, 1),
    ]


@pytest.mark.asyncio
async def test_a_member_sees_only_their_own_row():
    project = uuid.uuid4()
    db = MagicMock()
    db.execute = AsyncMock(
        side_effect=[
            _result(scalars=[]),  # manages nothing
            _result(scalars=[project]),  # their projects
            _result(rows=[(AN, DUE, utc(5, 2))]),
            _result(rows=[]),
            _result(scalars=[_user(AN, "An")]),
        ]
    )
    report = await get_on_time_report(db, _user(AN, "An"))
    assert report.scope == "me"
    assert [m.user_id for m in report.members] == [AN]
    done_query = str(db.execute.await_args_list[2].args[0])
    assert (
        "tasks.completed_at >=" in done_query and "tasks.assignee_id IN" in done_query
    )


@pytest.mark.asyncio
async def test_someone_elses_project_is_not_found():
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[_result(scalars=[]), _result(scalars=[])])
    with pytest.raises(HTTPException) as exc:
        await get_on_time_report(db, _user(AN, "An"), project_id=uuid.uuid4())
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_no_projects_gives_an_empty_report_without_more_queries():
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[_result(scalars=[]), _result(scalars=[])])
    report = await get_on_time_report(db, _user(AN, "An"))
    assert report.members == [] and db.execute.await_count == 2


def test_the_report_counts_in_vietnam_time():
    assert on_time.REPORT_TZ.key == "Asia/Ho_Chi_Minh"
