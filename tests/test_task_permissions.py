"""Creating and changing tasks needs task.create / task.update, not just project access."""

import importlib
import inspect
import re
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.modules.tasks import schemas
from app.modules.tasks.manager import task_manager

tasks_router = importlib.import_module("app.modules.tasks.router")
status_router = importlib.import_module("app.modules.tasks.status_router")
ROUTER_MODULES = [
    tasks_router,
    status_router,
    importlib.import_module("app.modules.tasks.comments_router"),
    importlib.import_module("app.modules.tasks.dependency_router"),
    importlib.import_module("app.modules.tasks.ai_router"),
]
FORBIDDEN = HTTPException(status_code=403, detail="project.missing_permission")

REQUIRED = {
    "create_task": "task.create",
    "update_task": "task.update",
    "update_task_status": "task.update",
    "update_task_position": "task.update",
    "assign_task": "task.update",
    "add_dependency": "task.update",
    "remove_dependency": "task.update",
    "request_ai_breakdown": "task.update",
    "request_ai_estimate": "task.update",
    "apply_cascade_deadline": "task.update",
}
READ_OR_COMMENT = ["get_tasks", "get_task", "get_comments", "add_comment"]


def _endpoint(name):
    """The endpoint function, whichever tasks router module defines it."""
    return next(getattr(m, name) for m in ROUTER_MODULES if hasattr(m, name))


@pytest.mark.parametrize("endpoint, code", REQUIRED.items())
def test_changing_endpoints_check_the_task_permission(endpoint, code):
    src = inspect.getsource(_endpoint(endpoint))
    assert f'require_project_permission("{code}")' in src
    assert "get_project_access(" not in src


@pytest.mark.parametrize("endpoint", READ_OR_COMMENT)
def test_reading_and_commenting_only_need_project_access(endpoint):
    src = inspect.getsource(_endpoint(endpoint))
    assert "get_project_access(" in src
    assert not re.search(r'require_project_permission\("task\.(create|update)"\)', src)


def _task():
    return SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4(), status="todo")


def _user():
    return SimpleNamespace(id=uuid.uuid4(), system_role="user", full_name="U")


@pytest.mark.asyncio
async def test_member_without_task_create_cannot_create_a_task():
    with (
        patch.object(
            tasks_router,
            "require_project_permission",
            new=MagicMock(return_value=AsyncMock(side_effect=FORBIDDEN)),
        ) as require,
        patch.object(task_manager, "create_task", new=AsyncMock()) as create,
    ):
        with pytest.raises(HTTPException) as exc:
            await tasks_router.create_task(
                schemas.TaskCreate(title="t", project_id=uuid.uuid4()),
                MagicMock(),
                MagicMock(),
                _user(),
            )
    assert exc.value.status_code == 403
    require.assert_called_once_with("task.create")
    create.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("is_pm, allowed", [(False, False), (True, True)])
async def test_status_override_needs_project_settings(is_pm, allowed):
    task = _task()
    db = MagicMock()
    db.flush = AsyncMock()
    with (
        patch.object(task_manager, "get_by_id", new=AsyncMock(return_value=task)),
        patch.object(
            status_router,
            "require_project_permission",
            new=MagicMock(return_value=AsyncMock()),
        ),
        patch.object(
            status_router.rbac_manager,
            "check_permission",
            new=AsyncMock(return_value=is_pm),
        ),
        patch.object(
            task_manager,
            "update_status",
            new=AsyncMock(side_effect=RuntimeError("moved")),
        ) as move,
    ):
        body = schemas.TaskStatusUpdate(status="done", override=True)
        if allowed:
            with pytest.raises(RuntimeError):
                await status_router.update_task_status(
                    task.id, body, MagicMock(), db, _user()
                )
            move.assert_awaited_once()
        else:
            with pytest.raises(HTTPException) as exc:
                await status_router.update_task_status(
                    task.id, body, MagicMock(), db, _user()
                )
            assert exc.value.detail == "auth.only_pm_override"
            move.assert_not_awaited()


# ── bulk status change (Kanban multi-select drag) ──────────────────────


def test_bulk_status_checks_the_task_permission():
    src = inspect.getsource(status_router.bulk_update_task_status)
    assert 'require_project_permission("task.update")' in src


def _bulk_db():
    db = MagicMock()
    db.rollback = AsyncMock()
    return db


@pytest.mark.asyncio
async def test_bulk_status_moves_what_it_can_and_reports_the_rest():
    ok, refused, forbidden = _task(), _task(), _task()
    missing = uuid.uuid4()
    tasks = {t.id: t for t in (ok, refused, forbidden)}

    async def permission(project_id, db, user):
        if project_id == forbidden.project_id:
            raise FORBIDDEN

    async def change(db, bg, task, status, override, user):
        if task is refused:
            raise HTTPException(status_code=400, detail="task.error_subtasks_not_done")

    db = _bulk_db()
    with (
        patch.object(
            task_manager,
            "get_by_id",
            new=AsyncMock(side_effect=lambda _db, i: tasks.get(i)),
        ),
        patch.object(
            status_router,
            "require_project_permission",
            new=MagicMock(return_value=permission),
        ),
        patch.object(
            status_router.rbac_manager,
            "check_permission",
            new=AsyncMock(return_value=False),
        ),
        patch.object(
            status_router, "_change_status", new=AsyncMock(side_effect=change)
        ) as move,
    ):
        body = schemas.TaskBulkStatusUpdate(
            task_ids=[ok.id, refused.id, forbidden.id, missing, ok.id], status="done"
        )
        res = await status_router.bulk_update_task_status(
            body, MagicMock(), db, _user()
        )

    assert res.moved == [ok.id]
    assert {(f.id, f.detail) for f in res.failed} == {
        (refused.id, "task.error_subtasks_not_done"),
        (forbidden.id, "project.missing_permission"),
        (missing, "task.not_found"),
    }
    # duplicates are moved once; the forbidden task never reaches the board rules
    assert move.await_count == 2
    db.rollback.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("is_pm", [False, True])
async def test_bulk_status_overrides_blockers_only_for_project_managers(is_pm):
    task = _task()
    with (
        patch.object(task_manager, "get_by_id", new=AsyncMock(return_value=task)),
        patch.object(
            status_router,
            "require_project_permission",
            new=MagicMock(return_value=AsyncMock()),
        ),
        patch.object(
            status_router.rbac_manager,
            "check_permission",
            new=AsyncMock(return_value=is_pm),
        ),
        patch.object(status_router, "_change_status", new=AsyncMock()) as move,
    ):
        body = schemas.TaskBulkStatusUpdate(task_ids=[task.id], status="in_progress")
        await status_router.bulk_update_task_status(
            body, MagicMock(), _bulk_db(), _user()
        )
    assert move.await_args.args[4] is is_pm  # override flag, same rule as one drag


@pytest.mark.asyncio
async def test_bulk_status_skips_tasks_already_there():
    task = _task()  # status todo
    with (
        patch.object(task_manager, "get_by_id", new=AsyncMock(return_value=task)),
        patch.object(status_router, "_change_status", new=AsyncMock()) as move,
    ):
        body = schemas.TaskBulkStatusUpdate(task_ids=[task.id], status="todo")
        res = await status_router.bulk_update_task_status(
            body, MagicMock(), _bulk_db(), _user()
        )
    assert res.moved == [task.id] and not res.failed
    move.assert_not_awaited()


def test_bulk_status_limits_the_number_of_tasks():
    from pydantic import ValidationError

    ids = [uuid.uuid4() for _ in range(schemas.MAX_BULK_TASKS + 1)]
    with pytest.raises(ValidationError):
        schemas.TaskBulkStatusUpdate(task_ids=ids, status="done")
    with pytest.raises(ValidationError):
        schemas.TaskBulkStatusUpdate(task_ids=[], status="done")
