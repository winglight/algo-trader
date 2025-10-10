"""WebSocket routes for the FastAPI backend."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status

from ..security import InvalidTokenError, TokenExpiredError
from ..websocket import WebSocketHub, authenticate_websocket

router = APIRouter()


@router.websocket("/ws/events")
async def websocket_events(websocket: WebSocket) -> None:
    """Handle incoming WebSocket connections for real-time events."""

    app = websocket.app
    settings = getattr(app.state, "settings", None)
    hub: WebSocketHub | None = getattr(app.state, "websocket_hub", None)
    if settings is None or hub is None:
        await websocket.close(code=status.WS_1011_INTERNAL_ERROR, reason="Server not ready")
        return

    try:
        _, metadata = await authenticate_websocket(websocket, settings.jwt_secret)
    except TokenExpiredError:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Token expired")
        return
    except InvalidTokenError:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Authentication failed")
        return

    client_id = websocket.query_params.get("client_id")
    if not isinstance(client_id, str) or not client_id:
        client_id = uuid.uuid4().hex

    await websocket.accept()
    await hub.register_client(client_id, websocket, user=metadata)

    try:
        await websocket.send_json(
            {
                "type": "welcome",
                "client_id": client_id,
                "username": metadata.get("username"),
                "roles": metadata.get("roles", []),
                "topics": await hub.list_subscriptions(client_id),
            }
        )

        while True:
            try:
                payload = await websocket.receive_json()
            except ValueError:
                await websocket.send_json({"type": "error", "message": "Invalid JSON payload"})
                continue
            if not isinstance(payload, dict):
                await websocket.send_json({"type": "error", "message": "Payload must be an object"})
                continue

            response = await hub.route_message(client_id, payload)
            if response is not None:
                await websocket.send_json(response)
    except WebSocketDisconnect:
        pass
    finally:
        await hub.unregister_client(client_id)
*** End of File
