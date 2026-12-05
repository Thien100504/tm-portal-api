"""The list routes are paged on the collection itself: no "/page" variant.

Read from the OpenAPI schema, which does not depend on how a FastAPI version
stores nested routers."""

from app.main import app

PAGED = (
    "/api/v1/projects",
    "/api/v1/projects/{project_id}/members",
    "/api/v1/workspaces/{workspace_id}/members",
)


def _paths():
    return {p.rstrip("/"): ops for p, ops in app.openapi()["paths"].items()}


def _query(op):
    return {p["name"] for p in op.get("parameters", []) if p["in"] == "query"}


def _response(op):
    schema = op["responses"]["200"]["content"]["application/json"]["schema"]
    if "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[-1]
        return app.openapi()["components"]["schemas"][name]
    return schema


def test_collections_are_paged_and_take_limit_offset():
    paths = _paths()
    for path in PAGED:
        op = paths[path]["get"]
        assert {"limit", "offset"} <= _query(op), path
        assert {"items", "total"} <= set(_response(op)["properties"]), path


def test_notifications_are_paged_by_cursor():
    op = _paths()["/api/v1/notifications"]["get"]
    params = _query(op)
    assert {"limit", "cursor", "unread_only", "entity_type"} <= params
    assert "offset" not in params


def test_no_page_suffix_routes():
    assert not [p for p in _paths() if p.endswith("/page")]
