"""Regression tests for the high-severity review findings (Dec 2026)."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

from app.database import get_db
from app.main import app
from app.modules.auth.schemas import UserSearchResult
from app.modules.projects import router as projects_router
from app.modules.projects.manager import project_manager
from app.modules.projects.schemas import ProjectMemberCreate


@pytest.mark.asyncio
@pytest.mark.parametrize("password", ["abcdefgh1", "Abcdefghi", "Xq7"])
async def test_weak_password_is_a_422_not_a_500(password):
    async def no_db():
        yield MagicMock()

    app.dependency_overrides[get_db] = no_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/v1/auth/register",
                json={
                    "email": "an@example.com",
                    "full_name": "Nguyễn Văn An",
                    "password": password,
                },
            )
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 422
    body = response.json()
    assert body["detail"] == "validation.error"
    error = body["errors"][0]
    assert error["loc"][-1] == "password"
    # the password itself never comes back (proxies and trackers log bodies)
    assert "input" not in error and "ctx" not in error
    assert password not in response.text


def test_search_results_leave_out_role_status_and_telegram():
    assert set(UserSearchResult.model_fields) == {
        "id",
        "email",
        "full_name",
        "avatar_url",
    }


def _project():
    return SimpleNamespace(
        id=uuid.uuid4(), owner_id=uuid.uuid4(), workspace_id=uuid.uuid4()
    )


async def _add_member(project, workspace):
    db = MagicMock()
    db.get = AsyncMock(return_value=workspace)
    with (
        patch.object(
            projects_router,
            "get_project_pm_access",
            new=AsyncMock(return_value=project),
        ),
        patch.object(project_manager, "get_member", new=AsyncMock(return_value=None)),
        patch.object(
            projects_router.user_manager,
            "get",
            new=AsyncMock(return_value=SimpleNamespace(full_name="X")),
        ),
        patch.object(project_manager, "validate_role", new=AsyncMock()),
        patch.object(
            project_manager, "is_workspace_member", new=AsyncMock(return_value=True)
        ),
        patch.object(project_manager, "add_member", new=AsyncMock()) as add,
        patch.object(projects_router.project_events, "emit", new=AsyncMock()),
    ):
        try:
            await projects_router.add_member(
                project.id,
                ProjectMemberCreate(user_id=uuid.uuid4()),
                MagicMock(),
                db,
                SimpleNamespace(id=uuid.uuid4(), full_name="PM"),
            )
        except HTTPException as exc:
            add.assert_not_awaited()
            return exc.detail
    return "added"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "workspace",
    [
        SimpleNamespace(type="personal", settings={}),
        SimpleNamespace(type="team", settings={"enable_members": False}),
        None,  # a project outside any workspace
    ],
)
async def test_no_members_outside_a_team_workspace_with_members_on(workspace):
    assert await _add_member(_project(), workspace) == "project.members_disabled"


@pytest.mark.asyncio
async def test_a_team_workspace_member_is_still_added():
    team = SimpleNamespace(type="team", settings={"enable_members": True})
    assert await _add_member(_project(), team) == "added"
