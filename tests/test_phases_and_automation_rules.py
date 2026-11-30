"""Behaviour of Waterfall phases and of the automation rule endpoints."""

import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.modules.phases import manager as phases_mod
from app.modules.phases.manager import phase_manager, require_waterfall
from app.modules.phases.schemas import PhaseCreate, PhaseTemplate, PhaseUpdate


def _phase(**kw):
    base = dict(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        name="Thiết kế",
        description=None,
        position=1,
        start_date=None,
        end_date=None,
        status="planned",
        started_at=None,
        completed_at=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _db(scalar=None, ordered=None):
    db = MagicMock()
    db.scalar = AsyncMock(return_value=scalar)
    db.flush, db.delete = AsyncMock(), AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock()
    return db


# ── Waterfall gate ──


def test_phases_only_for_waterfall():
    require_waterfall(SimpleNamespace(methodology="waterfall"))
    with pytest.raises(HTTPException) as e:
        require_waterfall(SimpleNamespace(methodology="scrum"))
    assert e.value.detail == "phase.error_not_waterfall"


@pytest.mark.asyncio
async def test_start_needs_the_previous_phases_done():
    with pytest.raises(HTTPException) as e:
        await phase_manager.start(_db(scalar=1), _phase(), override=False)
    assert e.value.detail == "phase.error_previous_not_done"


@pytest.mark.asyncio
async def test_start_with_override_or_when_previous_done():
    p = _phase()
    await phase_manager.start(_db(scalar=0), p, override=False)
    assert p.status == "in_progress" and p.started_at is not None
    p2 = _phase()
    db = _db(scalar=3)
    await phase_manager.start(db, p2, override=True)
    assert p2.status == "in_progress"
    db.scalar.assert_not_awaited()  # override skips the gate


@pytest.mark.asyncio
async def test_start_only_from_planned():
    with pytest.raises(HTTPException) as e:
        await phase_manager.start(_db(), _phase(status="done"), override=False)
    assert e.value.detail == "phase.error_not_planned"


@pytest.mark.asyncio
async def test_complete_needs_its_tasks_done():
    with pytest.raises(HTTPException) as e:
        await phase_manager.complete(
            _db(scalar=2), _phase(status="in_progress"), override=False
        )
    assert e.value.detail == "phase.error_tasks_not_done"
    p = _phase(status="in_progress")
    await phase_manager.complete(_db(scalar=0), p, override=False)
    assert p.status == "done" and p.completed_at is not None


@pytest.mark.asyncio
async def test_complete_only_from_in_progress_and_reopen_only_from_done():
    with pytest.raises(HTTPException):
        await phase_manager.complete(_db(), _phase(status="planned"), override=True)
    with pytest.raises(HTTPException):
        await phase_manager.reopen(_db(), _phase(status="planned"))
    p = _phase(status="done", completed_at="x")
    await phase_manager.reopen(_db(), p)
    assert p.status == "in_progress" and p.completed_at is None


# ── creating and ordering ──


@pytest.mark.asyncio
async def test_template_makes_back_to_back_phases():
    db = _db()
    with patch.object(phase_manager, "_ordered", AsyncMock(return_value=[])):
        phases = await phase_manager.create_template(
            db,
            uuid.uuid4(),
            PhaseTemplate(
                names=["Phân tích", "Thiết kế", "Lập trình"],
                start_date=date(2026, 12, 1),
                days_per_phase=14,
            ),
        )
    assert [p.position for p in phases] == [0, 1, 2]
    assert [(p.start_date, p.end_date) for p in phases] == [
        (date(2026, 12, 1), date(2026, 12, 14)),
        (date(2026, 12, 15), date(2026, 12, 28)),
        (date(2026, 12, 29), date(2027, 1, 11)),
    ]
    assert all(p.status == "planned" for p in phases)


@pytest.mark.asyncio
async def test_template_only_for_a_project_without_phases():
    with patch.object(phase_manager, "_ordered", AsyncMock(return_value=[_phase()])):
        with pytest.raises(HTTPException) as e:
            await phase_manager.create_template(
                _db(), uuid.uuid4(), PhaseTemplate(names=["A"])
            )
    assert e.value.detail == "phase.error_already_planned"


@pytest.mark.asyncio
async def test_new_phase_goes_last_and_the_number_is_capped():
    db = _db()
    with patch.object(
        phase_manager, "_ordered", AsyncMock(return_value=[_phase(), _phase()])
    ):
        p = await phase_manager.create(db, uuid.uuid4(), PhaseCreate(name="Kiểm thử"))
    assert p.position == 2 and p.status == "planned"
    with patch.object(
        phase_manager,
        "_ordered",
        AsyncMock(return_value=[_phase()] * phases_mod.MAX_PHASES),
    ):
        with pytest.raises(HTTPException) as e:
            await phase_manager.create(db, uuid.uuid4(), PhaseCreate(name="x"))
    assert e.value.detail == "phase.error_too_many"


@pytest.mark.asyncio
async def test_moving_a_phase_renumbers_the_others():
    a, b, c = (
        _phase(position=0, name="A"),
        _phase(position=1, name="B"),
        _phase(position=2, name="C"),
    )
    with patch.object(phase_manager, "_ordered", AsyncMock(return_value=[a, b, c])):
        await phase_manager.update(_db(), c, PhaseUpdate(position=0))
    assert [
        (x.name, x.position) for x in sorted((a, b, c), key=lambda x: x.position)
    ] == [("C", 0), ("A", 1), ("B", 2)]


@pytest.mark.asyncio
async def test_update_rejects_empty_name_and_end_before_start():
    from pydantic import ValidationError

    with pytest.raises(
        ValidationError
    ):  # the schema refuses it before the manager (422)
        PhaseUpdate(name="")
    with pytest.raises(HTTPException):
        await phase_manager.update(
            _db(),
            _phase(),
            PhaseUpdate(start_date=date(2026, 12, 10), end_date=date(2026, 12, 1)),
        )


@pytest.mark.asyncio
async def test_delete_keeps_the_tasks_and_renumbers():
    gone = _phase(position=0)
    rest = [_phase(position=1), _phase(position=2)]
    db = _db()
    with patch.object(phase_manager, "_ordered", AsyncMock(return_value=rest)):
        await phase_manager.delete(db, gone)
    assert "UPDATE tasks SET phase_id" in str(db.execute.await_args.args[0])
    db.delete.assert_awaited_once_with(gone)
    assert [p.position for p in rest] == [0, 1]


# ── automation rule endpoints ──


from app.modules.automation import router as rules  # noqa: E402


@pytest.fixture
def pm_ok():
    with (
        patch.object(rules, "get_project_pm_access", AsyncMock()) as pm,
        patch.object(rules, "get_project_access", AsyncMock()) as acc,
    ):
        yield pm, acc


@pytest.mark.asyncio
async def test_rule_endpoints_need_the_pm_and_commit(pm_ok):
    pm, _ = pm_ok
    rule = SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4(), is_active=True)
    db = MagicMock(commit=AsyncMock())
    user = SimpleNamespace(id=uuid.uuid4())
    with (
        patch.object(rules.automation_manager, "get", AsyncMock(return_value=rule)),
        patch.object(
            rules.automation_manager, "toggle", AsyncMock(return_value=rule)
        ) as tog,
        patch.object(rules.automation_manager, "delete", AsyncMock()) as dele,
    ):
        assert await rules.toggle_rule(rule.id, db, user) is rule
        await rules.delete_rule(rule.id, db, user)
    assert pm.await_count == 2 and db.commit.await_count == 2
    tog.assert_awaited_once()
    dele.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_rule_is_404(pm_ok):
    with patch.object(rules.automation_manager, "get", AsyncMock(return_value=None)):
        with pytest.raises(HTTPException) as e:
            await rules.get_rule(uuid.uuid4(), MagicMock(), SimpleNamespace(id=1))
    assert e.value.status_code == 404


@pytest.mark.asyncio
async def test_non_pm_cannot_change_a_rule():
    rule = SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4())
    with (
        patch.object(rules.automation_manager, "get", AsyncMock(return_value=rule)),
        patch.object(
            rules, "get_project_pm_access", AsyncMock(side_effect=HTTPException(403))
        ),
        patch.object(rules.automation_manager, "toggle", AsyncMock()) as tog,
    ):
        with pytest.raises(HTTPException) as e:
            await rules.toggle_rule(rule.id, MagicMock(), SimpleNamespace(id=1))
    assert e.value.status_code == 403
    tog.assert_not_awaited()


@pytest.mark.asyncio
async def test_list_and_create_rules(pm_ok):
    from app.modules.automation.schemas import AutomationRuleCreate

    pid = uuid.uuid4()
    db = MagicMock(commit=AsyncMock())
    with (
        patch.object(
            rules.automation_manager, "list_by_project", AsyncMock(return_value=["r"])
        ),
        patch.object(
            rules.automation_manager, "create", AsyncMock(return_value="new")
        ) as create,
        patch.object(rules.automation_manager, "update", AsyncMock(return_value="upd")),
        patch.object(
            rules.automation_manager,
            "get",
            AsyncMock(return_value=SimpleNamespace(project_id=pid)),
        ),
    ):
        assert await rules.list_rules(pid, db, SimpleNamespace(id=1)) == ["r"]
        data = AutomationRuleCreate(
            name="x",
            trigger_event="task.created",
            actions={"type": "set_priority", "value": "high"},
        )
        assert await rules.create_rule(pid, data, db, SimpleNamespace(id=1)) == "new"
        from app.modules.automation.schemas import AutomationRuleUpdate

        assert (
            await rules.update_rule(
                uuid.uuid4(), AutomationRuleUpdate(name="y"), db, SimpleNamespace(id=1)
            )
            == "upd"
        )
    create.assert_awaited_once()
