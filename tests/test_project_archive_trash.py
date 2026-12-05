"""Projects: archive (read-only), trash (restorable for TRASH_DAYS days), delete for good."""

import importlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.modules.ai import tools
from app.modules.projects import dependencies as deps
from app.modules.projects.manager import TRASH_DAYS, project_manager

projects_router = importlib.import_module("app.modules.projects.router")
tasks_router = importlib.import_module("app.modules.tasks.router")
comments_router = importlib.import_module("app.modules.tasks.comments_router")


def _project(**kw):
    data = {
        "id": uuid.uuid4(),
        "name": "Web shop",
        "description": None,
        "owner_id": uuid.uuid4(),
        "workspace_id": uuid.uuid4(),
        "methodology": "kanban",
        "status": "active",
        "is_deleted": False,
        "deleted_at": None,
        "deleted_by": None,
    }
    data.update(kw)
    return SimpleNamespace(**data)


def _err(exc):
    return exc.value.status_code, exc.value.detail


# ── archived = read-only ──────────────────────────────────────────────


def test_ensure_not_archived():
    deps.ensure_not_archived(_project())
    with pytest.raises(HTTPException) as exc:
        deps.ensure_not_archived(_project(status="archived"))
    assert _err(exc) == (409, "project.archived")


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [True, False])
async def test_every_change_is_refused_in_an_archived_project(owner):
    user = SimpleNamespace(id=uuid.uuid4())
    project = _project(status="archived", owner_id=user.id if owner else uuid.uuid4())
    with (
        patch.object(
            deps.project_manager,
            "get_project_for_user",
            AsyncMock(return_value=project),
        ),
        patch.object(
            deps.rbac_manager, "check_permission", AsyncMock(return_value=True)
        ),
    ):
        with pytest.raises(HTTPException) as exc:
            await deps.require_project_permission("task.update")(
                project.id, MagicMock(), user
            )
        assert _err(exc) == (409, "project.archived")
        # archiving / restoring it is the one change allowed
        got = await deps.get_project_pm_access(
            project.id, MagicMock(), user, allow_archived=True
        )
        assert got is project


@pytest.mark.asyncio
async def test_no_comment_in_an_archived_project():
    task = SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4(), is_deleted=False)
    with (
        patch.object(
            comments_router.task_manager, "get_by_id", AsyncMock(return_value=task)
        ),
        patch.object(
            comments_router,
            "get_project_access",
            AsyncMock(return_value=_project(status="archived")),
        ),
    ):
        with pytest.raises(HTTPException) as exc:
            await comments_router.add_comment(
                task.id,
                SimpleNamespace(content="hi"),
                MagicMock(),
                db=MagicMock(),
                current_user=SimpleNamespace(id=uuid.uuid4()),
            )
    assert _err(exc) == (409, "project.archived")


@pytest.mark.asyncio
async def test_the_assistant_does_not_change_an_archived_project():
    call = {
        "function": {"name": "create_task", "arguments": json.dumps({"title": "x"})}
    }
    out = await tools.dispatch_tool_call(
        call,
        uuid.uuid4(),
        SimpleNamespace(id=uuid.uuid4()),
        AsyncMock(),
        archived=True,
    )
    assert "FAILED: this project is archived" in out
    assert "project.archived" in out


@pytest.mark.asyncio
async def test_a_confirmed_delete_card_is_refused_once_archived():
    db = AsyncMock()
    db.get = AsyncMock(return_value=_project(status="archived"))
    action = {"project_id": str(uuid.uuid4()), "kind": "delete_tasks", "ids": []}
    with pytest.raises(HTTPException) as exc:
        await tools.execute_pending(db, action, SimpleNamespace(id=uuid.uuid4()))
    assert _err(exc) == (409, "project.archived")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "route, status", [("archive_project", "archived"), ("unarchive_project", "active")]
)
async def test_archive_and_unarchive(route, status):
    project = _project(status="active" if status == "archived" else "archived")
    pm = AsyncMock(return_value=project)
    update = AsyncMock(return_value=project)
    db = MagicMock()
    db.get = AsyncMock(return_value=SimpleNamespace(archived_at=None))
    with (
        patch.object(projects_router, "get_project_pm_access", pm),
        patch.object(projects_router.project_manager, "update", update),
    ):
        await getattr(projects_router, route)(
            project.id, db=db, current_user=MagicMock()
        )
    assert pm.await_args.kwargs == {"allow_archived": True}
    expected = {"status": status}
    if status == "active":  # no longer counted as archived with its workspace
        expected["archived_with_workspace"] = False
    assert update.await_args.kwargs["obj_in"] == expected


@pytest.mark.asyncio
async def test_a_project_of_an_archived_workspace_is_not_restored_alone():
    project = _project(status="archived")
    update = AsyncMock()
    db = MagicMock()
    db.get = AsyncMock(
        return_value=SimpleNamespace(archived_at=datetime(2026, 12, 1, tzinfo=UTC))
    )
    with (
        patch.object(
            projects_router, "get_project_pm_access", AsyncMock(return_value=project)
        ),
        patch.object(projects_router.project_manager, "update", update),
        pytest.raises(HTTPException) as exc,
    ):
        await projects_router.unarchive_project(
            project.id, db=db, current_user=MagicMock()
        )
    assert _err(exc) == (409, "workspace.archived")
    update.assert_not_awaited()


# ── trash ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_trash_lists_with_the_purge_date():
    when = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)
    who = uuid.uuid4()
    project = _project(is_deleted=True, deleted_at=when, deleted_by=who)
    db = MagicMock()
    db.get = AsyncMock(return_value=SimpleNamespace(full_name="Lan Nguyen"))
    with patch.object(
        projects_router.project_manager,
        "trashed_for_user",
        AsyncMock(return_value=[project]),
    ):
        [row] = await projects_router.get_trash(None, db=db, current_user=MagicMock())
    assert row.purge_at == when + timedelta(days=TRASH_DAYS)
    assert row.deleted_by_name == "Lan Nguyen"


@pytest.mark.asyncio
async def test_trash_shows_own_projects_and_those_of_administered_workspaces():
    me = uuid.uuid4()
    mine = _project(owner_id=me, is_deleted=True)
    admin_ws = _project(is_deleted=True)
    other_ws = _project(is_deleted=True)
    result = MagicMock()
    result.scalars.return_value.all.return_value = [mine, admin_ws, other_ws]
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)

    async def is_admin(_db, _user, workspace_id):
        return workspace_id == admin_ws.workspace_id

    with patch(
        "app.modules.rbac.manager.rbac_manager._check_workspace_admin_access",
        side_effect=is_admin,
    ):
        got = await project_manager.trashed_for_user(db, me)
    assert got == [mine, admin_ws]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "found, owner, admin, expected",
    [
        (None, False, False, (404, "project.not_in_trash")),
        ("live", True, False, (404, "project.not_in_trash")),
        ("trashed", False, False, (403, "project.owner_only")),
    ],
)
async def test_trashed_project_checks(found, owner, admin, expected):
    user = SimpleNamespace(id=uuid.uuid4())
    project = None
    if found:
        project = _project(
            is_deleted=found == "trashed", owner_id=user.id if owner else uuid.uuid4()
        )
    db = MagicMock()
    db.get = AsyncMock(return_value=project)
    with patch.object(
        projects_router.rbac_manager,
        "_check_workspace_admin_access",
        AsyncMock(return_value=admin),
    ):
        with pytest.raises(HTTPException) as exc:
            await projects_router._trashed_project(db, uuid.uuid4(), user)
    assert _err(exc) == expected


@pytest.mark.asyncio
async def test_restore_takes_it_out_of_the_trash():
    project = _project(
        is_deleted=True, deleted_at=datetime.now(UTC), deleted_by=uuid.uuid4()
    )
    db = MagicMock(commit=AsyncMock())
    with patch.object(
        projects_router, "_trashed_project", AsyncMock(return_value=project)
    ):
        await projects_router.restore_project(
            project.id, db=db, current_user=MagicMock()
        )
    assert (project.is_deleted, project.deleted_at, project.deleted_by) == (
        False,
        None,
        None,
    )
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_forever_needs_the_project_name():
    project = _project(name="Web shop", is_deleted=True)
    db = MagicMock(execute=AsyncMock(), commit=AsyncMock())
    with patch.object(
        projects_router, "_trashed_project", AsyncMock(return_value=project)
    ):
        with pytest.raises(HTTPException) as exc:
            await projects_router.delete_project_forever(
                project.id, "Web", db=db, current_user=MagicMock()
            )
        assert _err(exc) == (400, "project.confirm_name_mismatch")
        db.execute.assert_not_awaited()
        # the name, ignoring case and surrounding spaces
        await projects_router.delete_project_forever(
            project.id, "  web SHOP ", db=db, current_user=MagicMock()
        )
    db.execute.assert_awaited_once()
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_purge_deletes_what_stayed_in_the_trash_too_long():
    ids = [uuid.uuid4(), uuid.uuid4()]
    result = MagicMock()
    result.scalars.return_value.all.return_value = ids
    db = MagicMock(commit=AsyncMock())
    db.execute = AsyncMock(return_value=result)
    cleanup = AsyncMock()
    with patch("app.modules.notifications.service.delete_for_project", cleanup):
        assert await project_manager.purge_expired_trash(db) == 2
    sql = str(db.execute.await_args.args[0])
    assert sql.startswith("DELETE FROM projects") and "deleted_at <" in sql
    # their notifications are in worker.notify's own database
    assert [c.args[0] for c in cleanup.await_args_list] == ids


@pytest.mark.asyncio
async def test_delete_forever_asks_worker_notify_to_drop_the_notifications():
    project = _project(name="Web shop", is_deleted=True)
    db = MagicMock(execute=AsyncMock(), commit=AsyncMock())
    cleanup = AsyncMock()
    with (
        patch.object(
            projects_router, "_trashed_project", AsyncMock(return_value=project)
        ),
        patch.object(
            projects_router.notification_service, "delete_for_project", cleanup
        ),
    ):
        await projects_router.delete_project_forever(
            project.id, "Web shop", db=db, current_user=MagicMock()
        )
    cleanup.assert_awaited_once_with(project.id)


@pytest.mark.asyncio
async def test_the_worker_scan_also_empties_the_trash():
    from app.workers import automation_worker

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=MagicMock())
    session.__aexit__ = AsyncMock(return_value=False)
    with (
        patch.object(automation_worker, "AsyncSessionLocal", return_value=session),
        patch.object(
            automation_worker, "scan_time_triggers", AsyncMock(return_value={"x": 0})
        ),
        patch.object(
            automation_worker.project_manager,
            "purge_expired_trash",
            AsyncMock(return_value=1),
        ) as purge,
        patch.object(automation_worker, "flush_outbox", return_value=0),
        patch.object(
            automation_worker, "purge_old_executions", AsyncMock(return_value=0)
        ),
    ):
        assert await automation_worker.scan_once() == {"x": 0}
    purge.assert_awaited_once()
