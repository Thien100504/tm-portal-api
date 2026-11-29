"""Sprints belong to Scrum projects: Kanban is continuous flow, Waterfall runs on phases."""

import importlib
import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.modules.sprints.schemas import SprintCreate

sprints_router = importlib.import_module("app.modules.sprints.router")


def _sprint_in():
    return SprintCreate(
        name="Sprint 1", start_date=date(2026, 12, 1), end_date=date(2026, 12, 14)
    )


async def _create(methodology):
    project = SimpleNamespace(id=uuid.uuid4(), methodology=methodology)
    create = AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))
    with (
        patch.object(
            sprints_router, "get_project_pm_access", AsyncMock(return_value=project)
        ),
        patch.object(sprints_router.sprint_manager, "create", create),
        patch.object(sprints_router.sprint_events, "emit", AsyncMock()),
    ):
        await sprints_router.create_sprint(
            project.id,
            _sprint_in(),
            MagicMock(),
            db=MagicMock(),
            current_user=MagicMock(),
        )
    return create


@pytest.mark.asyncio
@pytest.mark.parametrize("methodology", ["kanban", "waterfall"])
async def test_no_sprint_outside_scrum(methodology):
    with pytest.raises(HTTPException) as exc:
        await _create(methodology)
    assert (exc.value.status_code, exc.value.detail) == (400, "sprint.error_not_scrum")


@pytest.mark.asyncio
async def test_scrum_project_creates_sprints():
    create = await _create("scrum")
    create.assert_awaited_once()
