"""Waterfall phases: the gate between phases, and where phases exist."""

import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.modules.phases.manager import phase_manager, require_waterfall
from app.modules.phases.schemas import PhaseCreate


def _phase(status="planned", position=1):
    return SimpleNamespace(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        status=status,
        position=position,
        started_at=None,
        completed_at=None,
    )


def _db(scalar=0):
    db = AsyncMock()
    db.scalar = AsyncMock(return_value=scalar)
    return db


@pytest.mark.asyncio
async def test_a_phase_waits_for_the_ones_before_it():
    phase = _phase()
    with pytest.raises(HTTPException) as err:
        await phase_manager.start(_db(scalar=1), phase, override=False)
    assert err.value.detail == "phase.error_previous_not_done"
    assert phase.status == "planned"


@pytest.mark.asyncio
async def test_a_project_manager_can_override_the_gate():
    phase = _phase()
    db = _db(scalar=1)
    await phase_manager.start(db, phase, override=True)
    assert phase.status == "in_progress" and phase.started_at is not None
    db.scalar.assert_not_awaited()  # the earlier phases are not even checked


@pytest.mark.asyncio
async def test_only_a_planned_phase_starts():
    with pytest.raises(HTTPException) as err:
        await phase_manager.start(_db(), _phase(status="done"), override=True)
    assert err.value.detail == "phase.error_not_planned"


@pytest.mark.asyncio
async def test_open_tasks_keep_a_phase_open_unless_overridden():
    phase = _phase(status="in_progress")
    with pytest.raises(HTTPException) as err:
        await phase_manager.complete(_db(scalar=3), phase, override=False)
    assert err.value.detail == "phase.error_tasks_not_done"
    await phase_manager.complete(_db(scalar=3), phase, override=True)
    assert phase.status == "done" and phase.completed_at is not None


@pytest.mark.asyncio
async def test_reopen_only_a_done_phase():
    phase = _phase(status="done")
    phase.completed_at = "yesterday"
    await phase_manager.reopen(_db(), phase)
    assert phase.status == "in_progress" and phase.completed_at is None
    with pytest.raises(HTTPException):
        await phase_manager.reopen(_db(), phase)


def test_phases_exist_only_in_waterfall_projects():
    require_waterfall(SimpleNamespace(methodology="waterfall"))
    for methodology in ("kanban", "scrum"):
        with pytest.raises(HTTPException) as err:
            require_waterfall(SimpleNamespace(methodology=methodology))
        assert err.value.detail == "phase.error_not_waterfall"


def test_a_phase_cannot_end_before_it_starts():
    with pytest.raises(ValidationError, match="phase.error_end_before_start"):
        PhaseCreate(
            name="Design", start_date=date(2026, 12, 10), end_date=date(2026, 12, 1)
        )


@pytest.mark.asyncio
async def test_scrum_needs_a_workspace_with_sprints():
    from app.modules.projects.router import _check_methodology

    personal = SimpleNamespace(type="personal", settings={})
    team = SimpleNamespace(type="team", settings={})
    with pytest.raises(HTTPException) as err:
        await _check_methodology(
            AsyncMock(get=AsyncMock(return_value=personal)), uuid.uuid4(), "scrum"
        )
    assert err.value.detail == "project.error_scrum_needs_sprints"
    await _check_methodology(
        AsyncMock(get=AsyncMock(return_value=team)), uuid.uuid4(), "scrum"
    )
    # kanban and waterfall work everywhere
    await _check_methodology(
        AsyncMock(get=AsyncMock(return_value=personal)), uuid.uuid4(), "waterfall"
    )
