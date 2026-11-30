import asyncio
import json
import time
import uuid

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.database import AsyncSessionLocal
from app.modules.auth.dependencies import get_current_user_from_token
from app.modules.projects.manager import project_manager
from app.modules.websocket.manager import manager

router = APIRouter()

# seconds a new connection has to send {"type": "auth", "token": "..."}
AUTH_TIMEOUT = 10
# an open connection is checked again at most this often (on the page's pings):
# expired token, password changed, account locked, removed from the project
RECHECK_SECONDS = 60


async def _authenticate(websocket: WebSocket, token: str | None):
    """The user of a new connection, or None (the connection is then closed).

    The page sends the access token in its first message, so the token never
    appears in a URL (proxy / access logs). ?token= is still accepted for pages
    loaded before this release; it will be removed.
    Returns (user, accepted, token): accepted tells whether accept() was
    already called; the token is kept to check the connection again later.
    """
    accepted = False
    if not token:
        await websocket.accept()
        accepted = True
        try:
            raw = await asyncio.wait_for(websocket.receive_text(), timeout=AUTH_TIMEOUT)
            first = json.loads(raw)
            if isinstance(first, dict) and first.get("type") == "auth":
                token = first.get("token")
        except (asyncio.TimeoutError, ValueError, WebSocketDisconnect):
            token = None
    if not token:
        if not accepted:
            await websocket.accept()
        await websocket.close(code=1008, reason="Missing token")
        return None, True, None
    async with AsyncSessionLocal() as db:
        try:
            return await get_current_user_from_token(token, db), accepted, token
        except Exception:
            if not accepted:
                await websocket.accept()
            await websocket.close(code=1008, reason="Invalid or expired token")
            return None, True, None


async def _still_allowed(token: str, project_id: uuid.UUID | None) -> bool:
    """The same checks as when the connection opened (token valid and not issued
    before the last password change, account active) plus project membership."""
    async with AsyncSessionLocal() as db:
        try:
            user = await get_current_user_from_token(token, db)
        except Exception:
            return False
        if project_id is not None:
            return bool(
                await project_manager.get_project_for_user(db, project_id, user.id)
            )
        return True


async def _serve(
    websocket: WebSocket, token: str, project_id: uuid.UUID | None
) -> None:
    """Answer pings until the client leaves or the connection is no longer allowed."""
    checked = time.monotonic()
    while True:
        msg = await websocket.receive_text()
        if msg != "ping":
            continue
        if time.monotonic() - checked >= RECHECK_SECONDS:
            if not await _still_allowed(token, project_id):
                # the page refreshes its token and reconnects on 1008
                await websocket.close(code=1008, reason="Session no longer valid")
                return
            checked = time.monotonic()
        await websocket.send_text("pong")


@router.websocket("/global")
async def global_websocket_endpoint(
    websocket: WebSocket,
    token: str | None = None,
):
    """
    Global WebSocket endpoint for real-time app-wide notifications.
    Auth: the first message is {"type": "auth", "token": "<access token>"}.
    Receives: personal notifications (not project specific).
    """
    user, accepted, token = await _authenticate(websocket, token)
    if user is None:
        return

    user_id_str = str(user.id)
    # WS-2: manager.connect() instead of setdefault, so logging and cleanup are consistent
    await manager.connect(
        websocket, project_id=None, user_id=user_id_str, accepted=accepted
    )
    try:
        await _serve(websocket, token, None)
    except Exception:  # WebSocketDisconnect included
        pass
    finally:
        manager.disconnect(websocket, project_id=None, user_id=user_id_str)


@router.websocket("/projects/{project_id}")
async def websocket_endpoint(
    websocket: WebSocket,
    project_id: uuid.UUID,
    token: str | None = None,
):
    """
    WebSocket endpoint for real-time project updates.

    Auth: the first message is {"type": "auth", "token": "<access token>"}.
    Receives: invalidation events + personal notifications.
    """
    user, accepted, token = await _authenticate(websocket, token)
    if user is None:
        return

    async with AsyncSessionLocal() as db:
        project = await project_manager.get_project_for_user(db, project_id, user.id)
    if not project:
        if not accepted:
            await websocket.accept()
        await websocket.close(code=1008, reason="Not authorized for this project")
        return

    user_id_str = str(user.id)
    # WS-2: manager.connect() instead of setdefault, so logging and cleanup are consistent
    await manager.connect(
        websocket, project_id=project_id, user_id=user_id_str, accepted=accepted
    )
    try:
        await _serve(websocket, token, project_id)
    except Exception:  # WebSocketDisconnect included
        pass
    finally:
        manager.disconnect(websocket, project_id, user_id=user_id_str)
