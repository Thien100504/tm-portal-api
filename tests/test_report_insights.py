"""AI analysis of the Reports page: rules, the model's reply, cache and limits."""

import json
import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.modules.ai import llm
from app.modules.dashboard import report_insights as ri
from app.modules.dashboard.schemas import (
    MyTaskStats,
    OnTimeMember,
    OnTimeReport,
    PersonalStats,
    TeamMemberWorkload,
    UpcomingTask,
)

D0, D1 = date(2026, 11, 7), date(2026, 12, 6)


def member(name, done=0, on_time=0, late=0, overdue=0, avg_late=None):
    judged = on_time + late
    return OnTimeMember(
        user_id=uuid.uuid4(),
        full_name=name,
        email=f"{name.lower()}@example.com",
        done=done,
        on_time=on_time,
        late=late,
        no_deadline=done - judged,
        avg_days_late=avg_late,
        overdue_now=overdue,
        on_time_rate=round(on_time * 100 / judged, 1) if judged else None,
    )


def report(*members, scope="team", start=D0, end=D1):
    return OnTimeReport(
        date_from=start, date_to=end, scope=scope, members=list(members)
    )


def stats(overdue=0, upcoming=0, workload=(), blocked=0, todo=2, in_progress=1):
    task = UpcomingTask(
        id=uuid.uuid4(),
        title="t",
        deadline=datetime(2026, 12, 8, tzinfo=UTC),
        priority="medium",
        status="todo",
        project_id=uuid.uuid4(),
        project_name="P",
    )
    blocked_task = SimpleNamespace(id=uuid.uuid4())
    s = PersonalStats(
        my_tasks=MyTaskStats(todo=todo, in_progress=in_progress),
        overdue_count=overdue,
        my_projects_count=1,
        upcoming_tasks=[task] * upcoming,
        my_projects=[],
        team_workload=list(workload),
    )
    s.blocked_tasks = [blocked_task] * blocked  # only counted
    return s


def keys(signals):
    return [s.key.rsplit(".", 1)[1] for s in signals]


# ── numbers and rules ────────────────────────────────────────────────────────


def test_metrics_compare_with_the_period_before():
    now = report(
        member("An", done=6, on_time=4, late=2, overdue=1, avg_late=2.0),
        member("Binh", done=4, on_time=4),
    )
    before = report(
        member("An", done=3, on_time=1, late=2), member("Binh", done=2, on_time=2)
    )
    m = ri.metrics_of(now, before, stats(upcoming=2, blocked=1))
    assert (m.done, m.previous_done) == (10, 5)
    assert (m.on_time_rate, m.previous_on_time_rate) == (80.0, 60.0)
    assert m.avg_days_late == 2.0
    assert (m.overdue_now, m.due_this_week, m.blocked) == (1, 2, 1)


def test_a_member_report_counts_overdue_from_the_personal_stats():
    m = ri.metrics_of(
        report(member("Me", done=1, on_time=1), scope="me"),
        report(scope="me"),
        stats(overdue=3),
    )
    assert m.overdue_now == 3


def test_signals_put_risks_first_and_explain_the_change():
    now = report(member("An", done=6, on_time=2, late=4, overdue=2, avg_late=4.0))
    before = report(member("An", done=6, on_time=5, late=1))
    busy = TeamMemberWorkload(
        user_id=uuid.uuid4(),
        full_name="Binh",
        email="b@example.com",
        in_progress_count=5,
        todo_count=4,
        overdue_count=0,
    )
    s = stats(workload=[busy], upcoming=1, blocked=2)
    m = ri.metrics_of(now, before, s)
    signals = ri.build_signals(m, now, s)
    assert keys(signals) == [
        "rate_down",
        "late_days",
        "low_rate_members",
        "busy_members",
    ]
    assert signals[0].type == "risk"
    assert signals[0].params == {"rate": 33.3, "change": 50.0}
    assert signals[2].params["names"] == "An"


def test_the_snapshot_of_now_is_no_signal():
    # overdue, blocked and due this week: on the page's cards and the project insights
    now = report(member("An", done=2, on_time=1, late=1, overdue=5, avg_late=1.0))
    s = stats(upcoming=4, blocked=3)
    m = ri.metrics_of(now, report(member("An", done=2, on_time=1, late=1)), s)
    assert (m.overdue_now, m.blocked, m.due_this_week) == (
        5,
        3,
        4,
    )  # still told to the model
    assert ri.build_signals(m, now, s) == []


def test_good_periods_get_good_news():
    now = report(member("An", done=10, on_time=10))
    before = report(member("An", done=4, on_time=3, late=1))
    s = stats()
    signals = ri.build_signals(ri.metrics_of(now, before, s), now, s)
    assert keys(signals) == ["rate_up", "throughput_up", "rate_high"]
    assert {x.type for x in signals} == {"success"}


def test_long_name_lists_are_cut():
    assert ri._names(["A", "B", "C", "D", "E"]) == "A, B, C +2"


def test_the_model_gets_numbers_and_names_only():
    now = report(member("An", done=3, on_time=2, late=1, avg_late=1.0))
    s = stats()
    facts = ri._facts(ri.metrics_of(now, report(), s), now, s)
    assert "An: done 3, on time 2, late 1" in facts
    assert "previous period of the same length: 0" in facts


# ── the model's reply ────────────────────────────────────────────────────────

CLEAN = {
    "summary": "Nhóm hoàn thành 10 việc, tỷ lệ đúng hạn 80%.",
    "highlights": ["Tỷ lệ đúng hạn tăng 20 điểm"],
    "risks": ["An còn 1 việc quá hạn"],
    "recommendations": [
        "Chốt lại hạn chót với An",
        "Giữ nhịp tuần này",
        "Rà soát việc bị chặn",
        "Một",
        "Hai",
    ],
}


def _reply(body):
    content = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content), finish_reason="stop"
            )
        ]
    )


async def _ask(*bodies):
    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=[_reply(b) for b in bodies])
    with (
        patch.object(llm, "async_client", return_value=client),
        patch.object(llm, "task_model", return_value="m"),
        patch.object(llm, "task_options", return_value={}),
    ):
        result = await ri.ask_model("- Done in the period: 10", "vi")
    return result, client.chat.completions.create


@pytest.mark.asyncio
async def test_a_clean_reply_is_used_and_trimmed():
    result, create = await _ask(CLEAN)
    assert create.await_count == 1
    assert result["summary"] == CLEAN["summary"]
    assert len(result["recommendations"]) == 4
    prompt = create.call_args.kwargs["messages"][0]["content"]
    assert llm.SCRIPT_RULE in prompt and "Vietnamese" in prompt


@pytest.mark.asyncio
async def test_a_reply_in_another_script_is_asked_for_again_then_dropped():
    mixed = {**CLEAN, "risks": ["An 承担 quá nhiều việc"]}
    result, create = await _ask(mixed, CLEAN)
    assert create.await_count == 2 and result["risks"] == CLEAN["risks"]
    result, _ = await _ask(mixed, mixed)
    assert result is None


@pytest.mark.asyncio
async def test_an_unusable_reply_gives_nothing():
    assert (await _ask("not json"))[0] is None
    assert (await _ask({"summary": "", "risks": []}))[0] is None


# ── the endpoint's work ──────────────────────────────────────────────────────


def _env(monkeypatch, *, cached=None, configured=True, workspace=None, answer=CLEAN):
    now = report(member("An", done=4, on_time=3, late=1, avg_late=1.0))
    calls = {"reports": [], "stored": [], "asked": 0}

    async def on_time(db, user, ws, project, start, end):
        calls["reports"].append((start, end))
        return now if len(calls["reports"]) == 1 else report(start=start, end=end)

    async def ask(facts, lang):
        calls["asked"] += 1
        return answer

    async def store(key, result):
        calls["stored"].append(key)

    monkeypatch.setattr(
        ri.dashboard_manager, "get_personal_stats", AsyncMock(return_value=stats())
    )
    monkeypatch.setattr(ri, "get_on_time_report", on_time)
    monkeypatch.setattr(ri, "ask_model", ask)
    monkeypatch.setattr(ri, "_cached", AsyncMock(return_value=cached))
    monkeypatch.setattr(ri, "_store", store)
    monkeypatch.setattr(ri.llm, "is_configured", lambda: configured)
    monkeypatch.setattr(ri.llm, "task_model", lambda: "m")
    db = SimpleNamespace(get=AsyncMock(return_value=workspace), commit=AsyncMock())
    return db, calls


USER = SimpleNamespace(id=uuid.uuid4())


@pytest.mark.asyncio
async def test_the_period_is_compared_with_the_one_just_before(monkeypatch):
    db, calls = _env(monkeypatch)
    result = await ri.get_report_insights(db, USER, None, D0, D1, "vi")
    assert calls["reports"] == [
        (D0, D1),
        (D0 - timedelta(days=30), D0 - timedelta(days=1)),
    ]
    assert (result.previous_from, result.previous_to) == (
        date(2026, 10, 8),
        date(2026, 11, 6),
    )
    assert (
        result.ai_powered and result.summary == CLEAN["summary"] and result.model == "m"
    )
    assert (
        db.commit.await_count == 1
    )  # the connection is given back before the model runs
    assert len(calls["stored"]) == 1


@pytest.mark.asyncio
async def test_without_a_key_only_the_rule_signals_come_back(monkeypatch):
    db, calls = _env(monkeypatch, configured=False)
    result = await ri.get_report_insights(db, USER, None, D0, D1, "vi")
    assert calls["asked"] == 0
    assert not result.ai_powered and not result.ai_configured and result.summary is None
    assert result.signals


@pytest.mark.asyncio
async def test_a_workspace_without_ai_never_calls_the_model(monkeypatch):
    ws = SimpleNamespace(settings={"enable_ai": False}, type="team")
    db, calls = _env(monkeypatch, workspace=ws)
    result = await ri.get_report_insights(db, USER, uuid.uuid4(), D0, D1, "vi")
    assert calls["asked"] == 0 and result.ai_enabled is False and not result.ai_powered


@pytest.mark.asyncio
async def test_a_failed_reply_keeps_the_signals(monkeypatch):
    db, _ = _env(monkeypatch, answer=None)
    result = await ri.get_report_insights(db, USER, None, D0, D1, "en")
    assert not result.ai_powered and result.signals and result.ai_configured


@pytest.mark.asyncio
async def test_a_kept_copy_is_returned_without_work(monkeypatch):
    db, _ = _env(monkeypatch)
    first = await ri.get_report_insights(db, USER, None, D0, D1, "vi")
    kept = first.model_copy(update={"cached": True})
    db, calls = _env(monkeypatch, cached=kept)
    again = await ri.get_report_insights(db, USER, None, D0, D1, "vi")
    assert again.cached and calls["reports"] == [] and calls["asked"] == 0


@pytest.mark.asyncio
async def test_analyse_again_skips_the_copy_and_is_limited(monkeypatch):
    db, calls = _env(monkeypatch, cached=object())
    counter = {"n": 0}

    class FakeRedis:
        async def incr(self, key):
            counter["n"] += 1
            return counter["n"]

        async def expire(self, key, ttl):
            return True

        async def aclose(self):
            return None

    monkeypatch.setattr(ri, "redis_client", FakeRedis)
    for _ in range(ri.REFRESH_LIMIT):
        result = await ri.get_report_insights(
            db, USER, None, D0, D1, "vi", refresh=True
        )
        assert not result.cached
    with pytest.raises(HTTPException) as e:
        await ri.get_report_insights(db, USER, None, D0, D1, "vi", refresh=True)
    assert e.value.status_code == 429


@pytest.mark.asyncio
async def test_nothing_to_analyse_skips_the_model(monkeypatch):
    db, calls = _env(monkeypatch)
    empty = stats(todo=0, in_progress=0)
    monkeypatch.setattr(
        ri.dashboard_manager, "get_personal_stats", AsyncMock(return_value=empty)
    )

    async def nothing(db, user, ws, project, start, end):
        return report(start=start, end=end)

    monkeypatch.setattr(ri, "get_on_time_report", nothing)
    result = await ri.get_report_insights(db, USER, None, D0, D1, "vi")
    assert calls["asked"] == 0
    assert result.has_data is False and not result.ai_powered and result.signals == []


def test_the_cache_key_holds_user_period_and_language():
    key = ri._cache_key("u", None, D0, D1, "en")
    assert key == "report-ai:u:all:2026-11-07:2026-12-06:en"
