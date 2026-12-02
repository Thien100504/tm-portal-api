"""Search against a real Postgres: who a caller can find, and accent-insensitive
matching (unaccent) in member search and global search.

Runs only when TEST_PG_URL points to an empty, throwaway database (its tables
are created and dropped here), e.g.
TEST_PG_URL=postgresql+asyncpg://user:pass@127.0.0.1:5432/tm_search_it
"""

import os
import unicodedata
import uuid

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.base import Base
from app.models.project import Project
from app.models.task import Task
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.modules.auth.manager import user_manager
from app.modules.search.service import global_search

URL = os.environ.get("TEST_PG_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_PG_URL not set")


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(URL)
    async with engine.begin() as conn:
        # what migration e2c6a9d4b7f1 creates
        await conn.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS unaccent")
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield session
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


def _user(db, name, active=True):
    user = User(
        id=uuid.uuid4(),
        email=f"{uuid.uuid4().hex[:8]}@example.com",
        full_name=f"Nguyễn {name}",
        system_role="user",
        is_active=active,
    )
    db.add(user)
    return user


@pytest.mark.asyncio
async def test_only_active_people_of_a_shared_team_workspace(db):
    viewer = _user(db, "Viewer")
    owner = _user(db, "Owner")  # owns the team workspace, has no member row
    teammate = _user(db, "Teammate")
    inactive = _user(db, "Inactive", active=False)
    removed = _user(db, "Removed")
    elsewhere = _user(db, "Elsewhere")  # only in a workspace the viewer is not in
    personal_guest = _user(db, "Guest")  # only shares a personal workspace
    await db.flush()

    team = Workspace(name="Team", type="team", owner_id=owner.id, settings={})
    other = Workspace(name="Other", type="team", owner_id=elsewhere.id, settings={})
    personal = Workspace(name="Mine", type="personal", owner_id=viewer.id, settings={})
    db.add_all([team, other, personal])
    await db.flush()
    db.add_all(
        [
            WorkspaceMember(workspace_id=team.id, user_id=viewer.id),
            WorkspaceMember(workspace_id=team.id, user_id=teammate.id),
            WorkspaceMember(workspace_id=team.id, user_id=inactive.id),
            WorkspaceMember(workspace_id=team.id, user_id=removed.id, is_deleted=True),
            WorkspaceMember(workspace_id=personal.id, user_id=personal_guest.id),
        ]
    )
    await db.commit()

    found = {u.id for u in await user_manager.search_users(db, "nguyễn", viewer.id)}
    assert found == {viewer.id, owner.id, teammate.id}

    # narrowed to the team workspace: the same people
    in_team = await user_manager.search_users(db, "nguyễn", viewer.id, team.id)
    assert {u.id for u in in_team} == found
    # a workspace the viewer is not in, or a personal one: nobody
    assert await user_manager.search_users(db, "nguyễn", viewer.id, other.id) == []
    assert await user_manager.search_users(db, "nguyễn", viewer.id, personal.id) == []
    # matches by email as well, and nothing that does not match
    assert [
        u.id for u in await user_manager.search_users(db, owner.email[:6], viewer.id)
    ] == [owner.id]
    assert await user_manager.search_users(db, "zzz", viewer.id) == []


@pytest.mark.asyncio
async def test_member_search_ignores_accents(db):
    viewer = _user(db, "Viewer")
    duc = _user(db, "Văn Đức")
    await db.flush()
    team = Workspace(name="Team", type="team", owner_id=viewer.id, settings={})
    db.add(team)
    await db.flush()
    db.add(WorkspaceMember(workspace_id=team.id, user_id=duc.id))
    await db.commit()

    def found(q):
        return user_manager.search_users(db, q, viewer.id)

    # typed without accents, or in another case: still found
    assert {u.id for u in await found("nguyen")} == {viewer.id, duc.id}
    assert [u.id for u in await found("van duc")] == [duc.id]
    assert [u.id for u in await found("ĐỨC")] == [duc.id]
    # accents and none in one query; pasted NFD text
    assert [u.id for u in await found("văn duc")] == [duc.id]
    assert [u.id for u in await found(unicodedata.normalize("NFD", "Văn Đức"))] == [
        duc.id
    ]
    # a typed accent still counts
    assert await found("vân") == []
    # LIKE wildcards are literal, not "anything"
    assert await found("%") == []
    assert await found("_") == []


@pytest.mark.asyncio
async def test_global_search_ignores_accents(db):
    viewer = _user(db, "Viewer")
    await db.flush()
    team = Workspace(name="Team", type="team", owner_id=viewer.id, settings={})
    db.add(team)
    await db.flush()
    project = Project(name="Quản lý đơn hàng", workspace_id=team.id, owner_id=viewer.id)
    db.add(project)
    await db.flush()
    db.add_all(
        [
            Task(title="Trang chủ cửa hàng", project_id=project.id),
            Task(title="Thanh toán", project_id=project.id),
        ]
    )
    db.add(WorkspaceMember(workspace_id=team.id, user_id=viewer.id))
    await db.commit()

    result = await global_search(db, "don hang", team.id, viewer.id)
    assert [p["name"] for p in result["projects"]] == ["Quản lý đơn hàng"]
    result = await global_search(db, "trang chu", team.id, viewer.id)
    assert [t["title"] for t in result["tasks"]] == ["Trang chủ cửa hàng"]
    result = await global_search(db, "nguyen", team.id, viewer.id)
    assert [u["id"] for u in result["users"]] == [str(viewer.id)]
    # accents typed are meant: "thánh" is not "Thanh"
    result = await global_search(db, "thánh", team.id, viewer.id)
    assert result["tasks"] == []
    result = await global_search(db, "toán", team.id, viewer.id)
    assert [t["title"] for t in result["tasks"]] == ["Thanh toán"]
