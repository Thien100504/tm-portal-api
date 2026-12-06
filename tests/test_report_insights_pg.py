"""Which workspaces the AI report checks when no workspace is given, against a
real Postgres. Runs only when TEST_PG_URL points to an empty, throwaway database."""

import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.base import Base
from app.models.project import Project, ProjectMember
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.modules.dashboard.report_insights import ai_allowed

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


def _user(name):
    return User(
        id=uuid.uuid4(),
        email=f"{name}-{uuid.uuid4().hex[:6]}@example.com",
        full_name=name,
        system_role="user",
        is_active=True,
    )


def _ws(owner, ai=True):
    return Workspace(
        name=f"W {uuid.uuid4().hex[:4]}",
        type="team",
        owner_id=owner.id,
        settings={} if ai else {"enable_ai": False},
    )


@pytest.mark.asyncio
async def test_all_workspaces_need_ai_on_in_every_workspace_the_user_can_see(db):
    me, other = _user("me"), _user("other")
    db.add_all([me, other])
    await db.flush()
    mine = _ws(me)  # owner
    member = _ws(other)  # workspace member
    via_project = _ws(other, ai=False)  # only a project member there
    left = _ws(other, ai=False)  # left that workspace
    unrelated = _ws(other, ai=False)  # never in it
    db.add_all([mine, member, via_project, left, unrelated])
    await db.flush()
    db.add_all(
        [
            WorkspaceMember(workspace_id=member.id, user_id=me.id),
            WorkspaceMember(workspace_id=left.id, user_id=me.id, is_deleted=True),
        ]
    )
    project = Project(name="P", workspace_id=via_project.id, owner_id=other.id)
    db.add(project)
    await db.flush()
    db.add(ProjectMember(project_id=project.id, user_id=me.id, project_role="member"))
    await db.commit()

    # AI is off in a workspace whose project the user is in: no model for "all"
    assert await ai_allowed(db, me, None) is False
    # one workspace chosen: only its own setting counts
    assert await ai_allowed(db, me, mine.id) is True
    assert await ai_allowed(db, me, via_project.id) is False

    via_project.settings = {"enable_ai": True}
    await db.commit()
    # the workspace they left and the unrelated one have AI off, but do not count
    assert await ai_allowed(db, me, None) is True

    # a deleted project membership does not count either
    via_project.settings = {"enable_ai": False}
    await db.execute(
        ProjectMember.__table__.update()
        .where(ProjectMember.user_id == me.id)
        .values(is_deleted=True)
    )
    await db.commit()
    assert await ai_allowed(db, me, None) is True
