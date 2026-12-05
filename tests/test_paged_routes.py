"""The list routes are paged on the collection itself: no "/page" variant."""

from fastapi.routing import APIRoute

from app.main import app

PAGED = {
    "/api/v1/projects": "ProjectPage",
    "/api/v1/projects/{project_id}/members": "Page[ProjectMemberResponse]",
    "/api/v1/workspaces/{workspace_id}/members": "Page[WorkspaceMemberResponse]",
}


def _get_routes():
    return {
        r.path: r for r in app.routes if isinstance(r, APIRoute) and "GET" in r.methods
    }


def test_collections_are_paged_and_take_limit_offset():
    routes = _get_routes()
    for path, model in PAGED.items():
        route = routes[path]
        assert route.response_model.__name__ == model, path
        params = {p.alias for p in route.dependant.query_params}
        params |= {
            p.alias for d in route.dependant.dependencies for p in d.query_params
        }
        assert {"limit", "offset"} <= params, (path, params)


def test_notifications_are_paged_by_cursor():
    route = _get_routes()["/api/v1/notifications"]
    params = {p.alias for p in route.dependant.query_params}
    assert {"limit", "cursor", "unread_only", "entity_type"} <= params
    assert "offset" not in params


def test_no_page_suffix_routes():
    assert not [p for p in _get_routes() if p.endswith("/page")]
