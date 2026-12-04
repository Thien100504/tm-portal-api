"""
The project assistant changes the project's own details (name, description,
start / end dates) like the Edit project form: owner or project manager only,
no end before the start, and it says so when nothing changed.
"""

import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.modules.ai import tools
from app.modules.projects.manager import project_manager
from tests.test_ai_tool_results import TEAM, _call, _db, allowed  # noqa: F401


def _project(**values):
    base = dict(
        id=uuid.uuid4(),
        name="Web bán hàng online",
        description=None,
        start_date=date(2026, 12, 1),
        end_date=date(2027, 1, 31),
    )
    return SimpleNamespace(**{**base, **values})


async def _run(project, db=None, **args):
    db = db or _db()
    db.get = AsyncMock(return_value=project)

    async def apply(db, *, db_obj, obj_in):
        for key, value in obj_in.model_dump(exclude_unset=True).items():
            setattr(db_obj, key, value)
        return db_obj

    update = AsyncMock(side_effect=apply)
    with patch.object(project_manager, "update", update):
        out = await tools.dispatch_tool_call(
            _call("update_project", **args),
            project.id,
            SimpleNamespace(id=uuid.uuid4()),
            db,
            features=TEAM,
        )
    return out, update


def test_the_tool_is_offered_and_needs_project_settings():
    names = {t["function"]["name"] for t in tools.tools_for(TEAM, "kanban")}
    assert "update_project" in names
    assert tools.TOOL_PERMISSIONS["update_project"] == "project.settings"


@pytest.mark.asyncio
async def test_changes_the_dates(allowed):  # noqa: F811
    project = _project()
    out, update = await _run(project, start_date="2026-12-08", end_date="2027-02-28")
    assert update.await_args.kwargs["obj_in"].model_dump(exclude_unset=True) == {
        "start_date": date(2026, 12, 8),
        "end_date": date(2027, 2, 28),
    }
    assert out.startswith("[toast:success]")
    assert "chatbot.toast.project_updated" in out
    assert "OK: updated the project" in out and "start: 2026-12-08" in out


@pytest.mark.asyncio
async def test_none_clears_a_date(allowed):  # noqa: F811
    project = _project()
    out, update = await _run(project, end_date="none")
    assert update.await_args.kwargs["obj_in"].model_dump(exclude_unset=True) == {
        "end_date": None
    }
    assert "end: not set" in out


@pytest.mark.asyncio
async def test_the_same_values_are_no_change(allowed):  # noqa: F811
    out, update = await _run(
        _project(), start_date="2026-12-01", name="Web bán hàng online"
    )
    update.assert_not_awaited()
    assert out.startswith("OK: nothing changed")
    assert "do not say you updated it" in out


@pytest.mark.asyncio
async def test_the_end_cannot_be_before_the_start(allowed):  # noqa: F811
    # only the end is given: it is checked against the saved start
    out, update = await _run(_project(), end_date="2026-11-20")
    update.assert_not_awaited()
    assert (
        "FAILED: the end date (2026-11-20) is before the start date (2026-12-01)" in out
    )


@pytest.mark.asyncio
async def test_a_date_it_cannot_read_is_refused(allowed):  # noqa: F811
    out, update = await _run(_project(), start_date="next monday")
    update.assert_not_awaited()
    assert "FAILED: dates must look like 2026-12-10" in out


@pytest.mark.asyncio
async def test_without_project_settings_nothing_changes():
    with patch(
        "app.modules.rbac.manager.rbac_manager.check_permission",
        AsyncMock(return_value=False),
    ):
        out, update = await _run(_project(), name="Shop")
    update.assert_not_awaited()
    assert "FAILED: the user does not have the 'project.settings' permission" in out


@pytest.mark.asyncio
async def test_an_archived_project_is_not_changed(allowed):  # noqa: F811
    project = _project()
    db = _db()
    db.get = AsyncMock(return_value=project)
    update = AsyncMock()
    with patch.object(project_manager, "update", update):
        out = await tools.dispatch_tool_call(
            _call("update_project", name="Shop"),
            project.id,
            SimpleNamespace(id=uuid.uuid4()),
            db,
            features=TEAM,
            archived=True,
        )
    update.assert_not_awaited()
    assert "FAILED: this project is archived" in out
