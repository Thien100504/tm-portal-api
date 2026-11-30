import asyncio
import json
import uuid

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.database import AsyncSessionLocal
from app.modules.auth.dependencies import get_current_user_from_token
from app.modules.projects.manager import project_manager
from app.modules.websocket.manager import manager

router = APIRouter()

# seconds a new connection has to send {"type": "auth", "token": "..."}
AUTH_TIMEOUT = 10


async def _authenticate(websocket: WebSocket, token: str | None):
    """The user of a new connection, or None (the connection is then closed).

    The page sends the access token in its first message, so the token never
    appears in a URL (proxy / access logs). ?token= is still accepted for pages
    loaded before this release; it will be removed.
    Returns (user, accepted): accepted tells whether accept() was already called.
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
        return None, True
    async with AsyncSessionLocal() as db:
        try:
            return await get_current_user_from_token(token, db), accepted
        except Exception:
            if not accepted:
                await websocket.accept()
            await websocket.close(code=1008, reason="Invalid or expired token")
            return None, True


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
    user, accepted = await _authenticate(websocket, token)
    if user is None:
        return

    user_id_str = str(user.id)
    # WS-2: manager.connect() instead of setdefault, so logging and cleanup are consistent
    await manager.connect(
        websocket, project_id=None, user_id=user_id_str, accepted=accepted
    )
    try:
        while True:
            msg = await websocket.receive_text()
            if msg == "ping":
                await websocket.send_text("pong")
    except WebSocketDisconnect:
        manager.disconnect(websocket, project_id=None, user_id=user_id_str)
    except Exception:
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
    user, accepted = await _authenticate(websocket, token)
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
        while True:
            msg = await websocket.receive_text()
            if msg == "ping":
                await websocket.send_text("pong")
    except WebSocketDisconnect:
        manager.disconnect(websocket, project_id, user_id=user_id_str)
    except Exception:
        manager.disconnect(websocket, project_id, user_id=user_id_str)
