"""get_db must commit before the response is sent.

With the default (request) scope, FastAPI (0.118+) runs a yield dependency's
exit code after the response: a client that wrote something and read it back
right away could get the old rows, and a failing commit was never reported.
Every route therefore uses ``Depends(get_db, scope="function")``.
"""

from fastapi.routing import APIRoute, APIWebSocketRoute

from app.database import get_db
from app.main import app


def _db_dependencies(dependant, path=()):
    for sub in dependant.dependencies:
        trail = (*path, getattr(sub.call, "__name__", repr(sub.call)))
        if sub.call is get_db:
            yield trail, sub.scope
        yield from _db_dependencies(sub, trail)


def _routes(routes):
    """Every endpoint route. FastAPI 0.16x keeps an included router as one
    entry (it holds the original router) instead of copying its routes."""
    for route in routes:
        included = getattr(route, "original_router", None)
        if included is not None:
            yield from _routes(included.routes)
        elif isinstance(route, (APIRoute, APIWebSocketRoute)):
            yield route


def test_every_route_commits_before_responding():
    wrong = []
    seen = 0
    for route in _routes(app.routes):
        for trail, scope in _db_dependencies(route.dependant):
            seen += 1
            if scope != "function":
                wrong.append(f"{route.path}: {' -> '.join(trail)} (scope={scope!r})")
    assert seen > 50, "expected the routes to use get_db"
    assert not wrong, "get_db without scope='function':\n" + "\n".join(wrong)
