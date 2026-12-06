"""Someone who left a project (or was removed) gets no more news of its tasks
and is taken off its open tasks, while everyone who can still open the project
(workspace owner and members included) keeps getting it; against a real Postgres.

Runs only when TEST_PG_URL points to an empty, throwaway database."""

import os
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.events.task_events import StakeholderHandler
from app.models.base import Base
from app.models.project import Project, ProjectMember
from app.models.task import Task
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.modules.automation import time_triggers
from app.modules.projects.manager import project_manager
from app.modules.projects.membership import active_member_ids
from app.modules.workspaces import lifecycle
from app.modules.workspaces.manager import workspace_manager

URL = os.environ.get("TEST_PG_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_PG_URL not set")


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(URL)
    async with engine.begin() as conn:
        await conn.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS unaccent")
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield session
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


async def _setup(db):
    """A team workspace, one project; the owner, Lan and Minh are in it."""
    people = {}
    for name in ("Owner", "Lan", "Minh", "Out"):
        people[name] = User(
            id=uuid.uuid4(),
            email=f"{name.lower()}-{uuid.uuid4().hex[:6]}@example.com",
            full_name=name,
            system_role="user",
            is_active=True,
        )
    db.add_all(people.values())
    await db.flush()
    ws = Workspace(name="Team", type="team", owner_id=people["Owner"].id, settings={})
    db.add(ws)
    await db.flush()
    db.add_all(
        WorkspaceMember(workspace_id=ws.id, user_id=people[n].id)
        for n in ("Lan", "Minh")
    )
    project = Project(name="Shop", workspace_id=ws.id, owner_id=people["Owner"].id)
    db.add(project)
    await db.flush()
    db.add_all(
        ProjectMember(
            project_id=project.id, user_id=people[n].id, project_role="member"
        )
        for n in ("Lan", "Minh")
    )
    await db.flush()
    return ws, project, people


def _task(db, project, assignee, creator, status="todo", **kw):
    task = Task(
        project_id=project.id,
        workspace_id=project.workspace_id,
        title=f"Task {uuid.uuid4().hex[:4]}",
        status=status,
        assignee_id=assignee.id,
        created_by=creator.id,
        **kw,
    )
    db.add(task)
    return task


@pytest.mark.asyncio
async def test_only_people_still_in_the_project_count(db):
    ws, project, p = await _setup(db)
    p["Minh"].is_active = False  # blocked account
    await db.commit()
    ids = [p[n].id for n in ("Owner", "Lan", "Minh", "Out")] + [None]
    assert await active_member_ids(db, project.id, ids) == {p["Owner"].id, p["Lan"].id}


@pytest.mark.asyncio
async def test_notifications_follow_who_can_open_the_project(db):
    """Same rule as get_project_for_user: a workspace owner or Workspace Admin
    who is not in the project still hears about its tasks."""
    ws, _, p = await _setup(db)
    for name in ("WsAdmin", "Gone"):
        p[name] = User(
            id=uuid.uuid4(),
            email=f"{name.lower()}-{uuid.uuid4().hex[:6]}@example.com",
            full_name=name,
            system_role="user",
            is_active=True,
        )
    db.add_all([p["WsAdmin"], p["Gone"]])
    await db.flush()
    db.add_all(
        [
            WorkspaceMember(workspace_id=ws.id, user_id=p["WsAdmin"].id),
            WorkspaceMember(workspace_id=ws.id, user_id=p["Gone"].id, is_deleted=True),
        ]
    )
    # Lan's own project: the workspace owner and WsAdmin are not in it
    lans = Project(name="Lan's", workspace_id=ws.id, owner_id=p["Lan"].id)
    db.add(lans)
    await db.flush()
    await db.commit()

    names = ("Owner", "WsAdmin", "Lan", "Minh", "Gone", "Out")
    counted = await active_member_ids(db, lans.id, [p[n].id for n in names])
    for name in names:
        can_open = (
            await project_manager.get_project_for_user(db, lans.id, p[name].id)
            is not None
        )
        assert can_open == (p[name].id in counted), name
    assert counted == {p[n].id for n in ("Owner", "WsAdmin", "Lan", "Minh")}

    # the workspace owner created a task in Lan's project: told when it is done
    task = _task(db, lans, p["Lan"], p["Owner"])
    await db.commit()
    # Minh (a member) marks it done
    ctx = SimpleNamespace(event_type="task.updated", db=db, task=task, actor=p["Minh"])
    await StakeholderHandler().handle(ctx)
    assert ctx.stakeholders == {p["Lan"].id, p["Owner"].id}


@pytest.mark.asyncio
async def test_leaving_takes_the_member_off_open_tasks_only(db):
    ws, project, p = await _setup(db)
    open_task = _task(db, project, p["Lan"], p["Owner"])
    done_task = _task(db, project, p["Lan"], p["Owner"], status="done")
    await db.commit()

    await lifecycle.leave_workspace(db, ws, p["Lan"])

    await db.refresh(open_task)
    await db.refresh(done_task)
    assert open_task.assignee_id is None
    assert done_task.assignee_id == p["Lan"].id  # kept for the on-time report


@pytest.mark.asyncio
async def test_removing_from_the_workspace_or_the_project_unassigns_too(db):
    ws, project, p = await _setup(db)
    lan_task = _task(db, project, p["Lan"], p["Owner"])
    minh_task = _task(db, project, p["Minh"], p["Owner"])
    await db.commit()

    pushed = AsyncMock()
    with patch("app.modules.websocket.manager.manager.broadcast_to_project", pushed):
        await workspace_manager.remove_workspace_member(
            db, ws.id, p["Lan"].id, p["Owner"]
        )
        await project_manager.remove_member(db, project.id, p["Minh"].id)
        await db.commit()

    await db.refresh(lan_task)
    await db.refresh(minh_task)
    assert lan_task.assignee_id is None and minh_task.assignee_id is None
    # open boards refetch, so nobody still sees the old name on the cards
    assert pushed.await_count == 2
    assert {c.args[0] for c in pushed.await_args_list} == {project.id}
    assert pushed.await_args.args[1] == {"action": "invalidate", "entity": "tasks"}


@pytest.mark.asyncio
async def test_task_events_skip_someone_who_left(db):
    ws, project, p = await _setup(db)
    task = _task(db, project, p["Lan"], p["Minh"])
    await db.commit()
    await lifecycle.leave_workspace(db, ws, p["Minh"])  # the creator leaves
    await db.refresh(task)

    ctx = SimpleNamespace(event_type="task.updated", db=db, task=task, actor=p["Owner"])
    await StakeholderHandler().handle(ctx)
    assert ctx.stakeholders == {p["Lan"].id}


async def _gone(db, user):
    """Out of the project and of the workspace (a workspace member can still open it)."""
    for model in (ProjectMember, WorkspaceMember):
        await db.execute(
            model.__table__.update()
            .where(model.user_id == user.id)
            .values(is_deleted=True)
        )


@pytest.mark.asyncio
async def test_reminders_go_to_someone_still_in_the_project(db):
    ws, project, p = await _setup(db)
    deadline = datetime.now(UTC) - timedelta(hours=1)
    task = _task(db, project, p["Lan"], p["Minh"], deadline=deadline)
    await db.commit()
    sent = AsyncMock()
    with patch.object(time_triggers.notif_svc, "create_and_push", sent):
        # the assignee left without the task being unassigned (older data)
        await _gone(db, p["Lan"])
        await time_triggers._remind(db, task, "task.overdue")
        assert sent.await_args.kwargs["user_id"] == p["Minh"].id  # the creator instead

        sent.reset_mock()
        await _gone(db, p["Minh"])
        await time_triggers._remind(db, task, "task.overdue")
        sent.assert_not_awaited()  # nobody left to remind


@pytest.mark.asyncio
async def test_the_assistant_hears_about_a_deadline_after_the_project_end(db):
    from app.modules.ai.tools.tasks import _after_project_end

    ws, project, p = await _setup(db)
    project.end_date = datetime(2026, 12, 20).date()
    late = _task(
        db,
        project,
        p["Lan"],
        p["Owner"],
        deadline=datetime(2026, 12, 28, 10, tzinfo=UTC),
    )
    ok = _task(
        db,
        project,
        p["Lan"],
        p["Owner"],
        deadline=datetime(2026, 12, 18, 10, tzinfo=UTC),
    )
    await db.commit()
    assert "after the project's end date (2026-12-20)" in await _after_project_end(
        db, late, None
    )
    assert await _after_project_end(db, ok, None) == ""
