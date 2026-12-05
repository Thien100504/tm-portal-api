"""Workspace archive / restore, handing over, leaving, and the system admin's
workspace and project actions with their audit log, against a real Postgres.

Runs only when TEST_PG_URL points to an empty, throwaway database (its tables
are created and dropped here), like tests/test_user_search_pg.py.
"""

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.audit import AdminAuditLog
from app.models.base import Base
from app.models.project import Project, ProjectMember
from app.models.rbac import Role
from app.models.task import Task
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.modules.admin import router as admin_router
from app.modules.admin import system
from app.modules.admin.manager import admin_manager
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


def _user(db, name, **kw):
    user = User(
        id=uuid.uuid4(),
        email=f"{name.lower()}-{uuid.uuid4().hex[:6]}@example.com",
        full_name=name,
        system_role=kw.pop("system_role", "user"),
        is_active=kw.pop("is_active", True),
        **kw,
    )
    db.add(user)
    return user


async def _team(db, owner, *members, name="Team"):
    ws = Workspace(name=name, type="team", owner_id=owner.id, settings={})
    db.add(ws)
    await db.flush()
    db.add_all(WorkspaceMember(workspace_id=ws.id, user_id=m.id) for m in members)
    await db.flush()
    return ws


def _project(db, ws, owner, name="Shop", **kw):
    project = Project(name=name, workspace_id=ws.id, owner_id=owner.id, **kw)
    db.add(project)
    return project


async def _status(db, project):
    await db.refresh(project)
    return project.status, project.archived_with_workspace


# ── archive / restore ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_archiving_a_workspace_archives_its_projects_and_restores_only_those(db):
    owner = _user(db, "Owner")
    await db.flush()
    ws = await _team(db, owner)
    live = _project(db, ws, owner, "Live")
    archived_alone = _project(db, ws, owner, "Old", status="archived")
    await db.commit()

    await lifecycle.archive_workspace(db, ws)
    assert ws.archived_at is not None
    assert await _status(db, live) == ("archived", True)
    assert await _status(db, archived_alone) == ("archived", False)

    # view only: no new project, no second archive
    with pytest.raises(HTTPException) as exc:
        await lifecycle.ensure_workspace_id_active(db, ws.id)
    assert exc.value.detail == "workspace.archived"
    with pytest.raises(HTTPException) as exc:
        await lifecycle.archive_workspace(db, ws)
    assert exc.value.detail == "workspace.already_archived"

    await lifecycle.unarchive_workspace(db, ws)
    assert ws.archived_at is None
    assert await _status(db, live) == ("active", False)
    # archived on its own: stays archived
    assert await _status(db, archived_alone) == ("archived", False)


@pytest.mark.asyncio
async def test_the_last_personal_workspace_is_kept(db):
    me = _user(db, "Me")
    await db.flush()
    mine = Workspace(name="Mine", type="personal", owner_id=me.id, settings={})
    db.add(mine)
    await db.commit()

    with pytest.raises(HTTPException) as exc:
        await lifecycle.archive_workspace(db, mine)
    assert exc.value.detail == "workspace.last_personal"

    # with a second one, either can be archived; the archived one does not
    # count as "kept", so the other can no longer be deleted
    second = Workspace(name="Second", type="personal", owner_id=me.id, settings={})
    db.add(second)
    await db.commit()
    await lifecycle.archive_workspace(db, mine)
    with pytest.raises(HTTPException) as exc:
        await workspace_manager.ensure_deletable(db, second)
    assert exc.value.detail == "workspace.last_personal"
    # the archived one can be deleted (it is not the one kept)
    await workspace_manager.ensure_deletable(db, mine)


@pytest.mark.asyncio
async def test_a_workspace_with_projects_cannot_be_deleted(db):
    owner = _user(db, "Owner")
    await db.flush()
    ws = await _team(db, owner)
    _project(db, ws, owner)
    await db.commit()
    with pytest.raises(HTTPException) as exc:
        await workspace_manager.ensure_deletable(db, ws)
    assert exc.value.detail == "workspace.not_empty"


# ── handing over ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_transfer_to_a_member_keeps_the_old_owner_as_workspace_admin(db):
    owner, lan, outsider = _user(db, "Owner"), _user(db, "Lan"), _user(db, "Out")
    await db.flush()
    admin_role = Role(name="Workspace Admin", scope="workspace", is_system_default=True)
    db.add(admin_role)
    ws = await _team(db, owner, lan)
    await db.commit()

    for target, detail in [
        (outsider.id, "workspace.new_owner_not_member"),
        (owner.id, "workspace.already_owner"),
    ]:
        with pytest.raises(HTTPException) as exc:
            await lifecycle.transfer_ownership(db, ws, target)
        assert exc.value.detail == detail

    await lifecycle.transfer_ownership(db, ws, lan.id)
    assert ws.owner_id == lan.id
    rows = {
        m.user_id: m
        for m in await db.scalars(
            select(WorkspaceMember).where(WorkspaceMember.workspace_id == ws.id)
        )
    }
    assert rows[owner.id].role_id == admin_role.id and not rows[owner.id].is_deleted
    # an owner is never listed as a member as well
    assert rows[lan.id].is_deleted

    # both still see it, with the right role, and it counts 2 people
    mine = {s["id"]: s for s in await workspace_manager.summaries(db, lan)}
    theirs = {s["id"]: s for s in await workspace_manager.summaries(db, owner)}
    assert mine[ws.id]["my_role"] == "owner"
    assert theirs[ws.id]["my_role"] == "Workspace Admin"
    assert mine[ws.id]["members_count"] == 2


@pytest.mark.asyncio
async def test_a_personal_workspace_cannot_be_handed_over(db):
    me, friend = _user(db, "Me"), _user(db, "Friend")
    await db.flush()
    mine = Workspace(name="Mine", type="personal", owner_id=me.id, settings={})
    db.add(mine)
    await db.flush()
    db.add(WorkspaceMember(workspace_id=mine.id, user_id=friend.id))
    await db.commit()
    with pytest.raises(HTTPException) as exc:
        await lifecycle.transfer_ownership(db, mine, friend.id)
    assert exc.value.detail == "workspace.personal_not_transferable"


# ── leaving ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_leaving_ends_the_membership_and_project_places(db):
    owner, lan, binh = _user(db, "Owner"), _user(db, "Lan"), _user(db, "Binh")
    await db.flush()
    ws = await _team(db, owner, lan, binh)
    shop = _project(db, ws, owner)
    blog = _project(db, ws, binh, "Blog")
    await db.flush()
    db.add_all(
        [
            ProjectMember(project_id=shop.id, user_id=lan.id, project_role="member"),
            ProjectMember(project_id=shop.id, user_id=binh.id, project_role="member"),
        ]
    )
    await db.commit()

    with pytest.raises(HTTPException) as exc:
        await lifecycle.leave_workspace(db, ws, owner)
    assert exc.value.detail == "workspace.owner_cannot_leave"
    # Binh owns Blog: hands it over first
    with pytest.raises(HTTPException) as exc:
        await lifecycle.leave_workspace(db, ws, binh)
    assert exc.value.detail == "workspace.leave_owns_projects"
    assert blog.owner_id == binh.id

    await lifecycle.leave_workspace(db, ws, lan)
    member = await db.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == ws.id, WorkspaceMember.user_id == lan.id
        )
    )
    place = await db.scalar(
        select(ProjectMember).where(
            ProjectMember.project_id == shop.id, ProjectMember.user_id == lan.id
        )
    )
    assert member.is_deleted and place.is_deleted
    assert ws.id not in {w.id for w in await workspace_manager.list_workspaces(db, lan)}
    with pytest.raises(HTTPException) as exc:
        await lifecycle.leave_workspace(db, ws, lan)
    assert exc.value.detail == "workspace.not_member"


# ── system admin ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_admin_actions_are_logged_with_the_change(db):
    admin = _user(db, "Admin", system_role="admin")
    owner, lan = _user(db, "Owner"), _user(db, "Lan")
    await db.flush()
    ws = await _team(db, owner, lan)
    shop = _project(db, ws, owner)
    await db.commit()

    await admin_router.archive_workspace(ws.id, db=db, current_user=admin)
    assert await _status(db, shop) == ("archived", True)
    # a project of an archived workspace comes back with the workspace only
    with pytest.raises(HTTPException) as exc:
        await admin_router.unarchive_project(shop.id, db=db, current_user=admin)
    assert exc.value.detail == "workspace.archived"
    row = await admin_router.unarchive_workspace(ws.id, db=db, current_user=admin)
    assert row["archived_at"] is None and row["members_count"] == 2

    await admin_router.archive_project(shop.id, db=db, current_user=admin)
    assert await _status(db, shop) == ("archived", False)

    # refused before anything is written: no entry
    with pytest.raises(HTTPException):
        await admin_router.delete_workspace(ws.id, db=db, current_user=admin)

    entries = (
        await db.scalars(select(AdminAuditLog).order_by(AdminAuditLog.created_at))
    ).all()
    assert [(e.action, e.target_label, e.actor_email) for e in entries] == [
        ("workspace.archive", "Team", admin.email),
        ("workspace.unarchive", "Team", admin.email),
        ("project.archive", "Shop", admin.email),
    ]
    page = await admin_router.audit_logs(
        action="project.archive", limit=50, offset=0, db=db
    )
    assert page["total"] == 1 and page["items"][0].target_id == shop.id


@pytest.mark.asyncio
async def test_admin_transfer_and_delete(db):
    admin = _user(db, "Admin", system_role="admin")
    owner, lan = _user(db, "Owner"), _user(db, "Lan")
    await db.flush()
    ws = await _team(db, owner, lan)
    await db.commit()

    body = admin_router.AdminWorkspaceTransfer(user_id=lan.id)
    row = await admin_router.transfer_workspace(ws.id, body, db=db, current_user=admin)
    assert row["owner_email"] == lan.email
    entry = await db.scalar(
        select(AdminAuditLog).where(AdminAuditLog.action == "workspace.transfer")
    )
    assert entry.details == {"before": owner.email, "after": lan.email}

    detail = await system.workspace_detail(db, ws.id)
    assert detail["owner"]["email"] == lan.email
    assert [m["email"] for m in detail["members"]] == [owner.email]

    await admin_router.delete_workspace(ws.id, db=db, current_user=admin)
    assert await db.get(Workspace, ws.id) is None
    assert await db.scalar(
        select(AdminAuditLog).where(AdminAuditLog.action == "workspace.delete")
    )


@pytest.mark.asyncio
async def test_overview_counts(db):
    now = datetime.now(UTC)
    _user(db, "Admin", system_role="admin", last_login_at=now)
    owner = _user(db, "Owner", last_login_at=now - timedelta(days=30))
    _user(db, "Blocked", is_active=False)
    await db.flush()
    ws = await _team(db, owner)
    shop = _project(db, ws, owner)
    _project(db, ws, owner, "Old", status="archived")
    await db.flush()
    db.add_all(
        [
            Task(title="a", project_id=shop.id, status="done"),
            Task(title="b", project_id=shop.id, deadline=now - timedelta(days=1)),
            Task(title="c", project_id=shop.id, is_deleted=True),
        ]
    )
    await db.commit()

    data = await system.overview(db)
    assert data["users"] == {
        "total": 3,
        "active": 2,
        "blocked": 1,
        "admins": 1,
        "new_7d": 3,
        "active_7d": 1,
    }
    assert data["workspaces"] == {"total": 1, "team": 1, "personal": 0, "archived": 0}
    assert data["projects"] == {"total": 2, "archived": 1}
    assert data["tasks"] == {"total": 2, "done": 1, "overdue": 1, "created_7d": 2}

    items, total = await system.list_projects(db)
    assert total == 2
    projects = {p["name"]: p for p in items}
    assert (projects["Shop"]["tasks_done"], projects["Shop"]["tasks_count"]) == (1, 2)
    assert projects["Old"]["status"] == "archived"


@pytest.mark.asyncio
async def test_admin_lists_are_paged_searched_and_filtered(db):
    owner = _user(db, "Nguyễn Văn Chủ")
    others = [_user(db, f"User {i}") for i in range(4)]
    blocked = _user(db, "Blocked", is_active=False)
    await db.flush()
    teams = []
    for i in range(5):
        teams.append(await _team(db, owner, name=f"Nhóm {i}"))
    mine = Workspace(name="Riêng", type="personal", owner_id=owner.id, settings={})
    db.add(mine)
    await db.flush()
    for i, ws in enumerate(teams):
        _project(db, ws, owner, f"Dự án {i}", status="archived" if i < 2 else "active")
    await db.commit()
    await lifecycle.archive_workspace(db, teams[0])

    # users: pages, search without accents, status
    page1, total = await admin_manager.list_users(db, limit=4, offset=0)
    page2, _ = await admin_manager.list_users(db, limit=4, offset=4)
    assert total == 6 and len(page1) == 4 and len(page2) == 2
    assert not {u.id for u in page1} & {u.id for u in page2}
    found, n = await admin_manager.list_users(db, q="nguyen van")
    assert n == 1 and found[0].id == owner.id
    found, n = await admin_manager.list_users(db, q=others[0].email[:12])
    assert n == 1 and found[0].id == others[0].id
    found, n = await admin_manager.list_users(db, status_filter="blocked")
    assert [u.id for u in found] == [blocked.id]

    # workspaces: search by owner, archived filter, the last personal one
    rows, n = await admin_manager.list_workspaces(db, q="nguyen", limit=2)
    assert n == 6 and len(rows) == 2
    rows, n = await admin_manager.list_workspaces(db, status_filter="archived")
    assert n == 1 and rows[0]["id"] == teams[0].id
    rows, _ = await admin_manager.list_workspaces(db, q="Riêng")
    assert rows[0]["is_last_personal"] is True
    rows, _ = await admin_manager.list_workspaces(db, q="nhom 3")
    assert [r["name"] for r in rows] == ["Nhóm 3"] and not rows[0]["is_last_personal"]

    # projects: search across workspace and owner, status
    items, n = await system.list_projects(db, q="du an 4")
    assert n == 1 and items[0]["name"] == "Dự án 4"
    items, n = await system.list_projects(db, q="Nhóm 1")
    assert n == 1 and items[0]["workspace_name"] == "Nhóm 1"
    # 2 archived on their own + 1 archived with its workspace (Nhóm 0's was already)
    items, n = await system.list_projects(db, status_filter="archived", limit=1)
    assert n == 2 and len(items) == 1
    items, n = await system.list_projects(db, status_filter="active")
    assert n == 3


@pytest.mark.asyncio
async def test_project_and_member_pages(db):
    from app.modules.projects.manager import project_manager

    owner = _user(db, "Owner")
    people = [
        _user(db, n)
        for n in ("Nguyễn An", "Trần Bình", "Lê Châu", "Phạm Dũng", "Võ Giang")
    ]
    outsider = _user(db, "Outsider")
    await db.flush()
    ws = await _team(db, owner, *people)
    other = await _team(db, outsider, name="Other")
    for i in range(7):
        _project(
            db,
            ws,
            owner,
            f"Dự án {i}",
            status="archived" if i < 2 else "active",
            # one transaction gives every row the same now(): order them by hand
            created_at=datetime.now(UTC) - timedelta(minutes=10 - i),
        )
    _project(db, other, outsider, "Not mine")
    await db.flush()
    shop = (await db.scalars(select(Project).where(Project.name == "Dự án 6"))).one()
    db.add_all(ProjectMember(project_id=shop.id, user_id=p.id) for p in people)
    await db.commit()

    # projects: only the ones the user can see, a page at a time, tab counts
    page = await project_manager.page_for_user(
        db, people[0].id, ws.id, "active", None, 3, 0
    )
    assert page["total"] == 5 and len(page["items"]) == 3
    assert (page["active_count"], page["archived_count"]) == (5, 2)
    assert [p.name for p in page["items"]] == ["Dự án 6", "Dự án 5", "Dự án 4"]
    nxt = await project_manager.page_for_user(
        db, people[0].id, ws.id, "active", None, 3, 3
    )
    assert [p.name for p in nxt["items"]] == ["Dự án 3", "Dự án 2"]
    found = await project_manager.page_for_user(
        db, people[0].id, None, "all", "du an 6", 20, 0
    )
    assert found["total"] == 1 and found["items"][0].member_count == 5
    assert (
        await project_manager.page_for_user(db, outsider.id, ws.id, "all", None, 20, 0)
    )["total"] == 0

    # members of the project and of the workspace: by name, searched
    members, total = await project_manager.members_page(db, shop.id, None, 2, 0)
    assert total == 5 and [m.user.full_name for m in members] == [
        "Lê Châu",
        "Nguyễn An",
    ]
    members, total = await project_manager.members_page(db, shop.id, "tran", 20, 0)
    assert total == 1 and members[0].user.full_name == "Trần Bình"
    members, total = await workspace_manager.members_page(db, ws.id, owner, None, 2, 2)
    assert total == 5 and [m.user.full_name for m in members] == [
        "Phạm Dũng",
        "Trần Bình",
    ]
    members, total = await workspace_manager.members_page(
        db, ws.id, owner, "giang", 20, 0
    )
    assert total == 1
