"""A new task in a personal workspace (members off) belongs to its owner."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.modules.tasks.manager import task_manager


def _db(workspace, owner_is_member=True):
    db = AsyncMock()
    db.get = AsyncMock(return_value=workspace)
    db.scalar = AsyncMock(return_value=workspace.owner_id if owner_is_member else None)
    return db


def _workspace(kind="personal", **settings):
    return SimpleNamespace(type=kind, owner_id=uuid.uuid4(), settings=settings)


@pytest.mark.asyncio
async def test_a_personal_task_goes_to_the_owner():
    ws = _workspace()
    got = await task_manager._personal_owner(_db(ws), uuid.uuid4(), uuid.uuid4())
    assert got == ws.owner_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ws, member",
    [
        (_workspace("team"), True),  # teams pick their assignee
        (_workspace(enable_members=True), True),  # members turned on
        (_workspace(), False),  # the owner left the project: the check would refuse it
    ],
)
async def test_no_auto_assignee_elsewhere(ws, member):
    got = await task_manager._personal_owner(
        _db(ws, member), uuid.uuid4(), uuid.uuid4()
    )
    assert got is None


@pytest.mark.asyncio
async def test_create_task_uses_it_only_when_no_assignee_is_given(monkeypatch):
    from app.modules.tasks.schemas import TaskCreate

    owner, other = uuid.uuid4(), uuid.uuid4()
    lookup = AsyncMock(return_value=owner)
    monkeypatch.setattr(task_manager, "_personal_owner", lookup)
    monkeypatch.setattr(task_manager, "_check_refs", AsyncMock())

    db = AsyncMock()
    db.add = lambda obj: None
    db.get = AsyncMock(return_value=SimpleNamespace(workspace_id=uuid.uuid4()))
    db.execute = AsyncMock(return_value=SimpleNamespace(scalar=lambda: 0))

    task = await task_manager.create_task(
        db, TaskCreate(title="Write report", project_id=uuid.uuid4()), uuid.uuid4()
    )
    assert task.assignee_id == owner

    lookup.reset_mock()
    task = await task_manager.create_task(
        db,
        TaskCreate(title="Write report", project_id=uuid.uuid4(), assignee_id=other),
        uuid.uuid4(),
    )
    assert task.assignee_id == other
    lookup.assert_not_awaited()
