"""User-scoped watchlist snapshots on the authenticated gateway WebSocket.

The account-service HTTP API remains authoritative. A gateway stream epoch resets
on process restart; each authoritative snapshot obtains a sequence.
No client-supplied username or topic suffix is used for delivery.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import logging
from typing import Any, Awaitable, Callable
from uuid import uuid4

TOPIC = "watchlist.changed"
LOGGER = logging.getLogger(__name__)


class WatchlistStream:
    def __init__(self) -> None:
        self.epoch = uuid4().hex
        self.sequence = 0
        # The existing Account API owns a deployment-level watchlist. Serialize
        # its successful HTTP operations and subscribe reads, not just sends.
        self.lock = asyncio.Lock()

    async def execute(self, operation: Callable[[], Awaitable[dict]], *,
                      username: str, hub: Any = None, publish: bool = False) -> dict:
        if not username or not username.strip():
            raise ValueError("Authenticated watchlist principal required")
        async with self.lock:
            result = await operation()  # Failure must not issue a new frame/version.
            if not isinstance(result, dict) or not isinstance(result.get("groups"), list):
                raise ValueError("Invalid authoritative watchlist snapshot")
            self.sequence += 1
            payload = deepcopy(result)
            payload["watchlistVersion"] = {"epoch": self.epoch, "sequence": self.sequence}
        if publish and hub is not None:
            try:
                await hub.broadcast_to_user(TOPIC, payload, username=username)
            except Exception:
                LOGGER.warning("Watchlist push unavailable; resubscribe restores snapshot")
        return payload

    async def move_item(self, operation: Callable[[], Awaitable[dict]], *, username: str) -> dict[str, bool]:
        if not username or not username.strip():
            raise ValueError("Authenticated watchlist principal required")
        async with self.lock:
            result = await operation()
            # Accept the previous Account service response during a rolling upgrade.
            return {"success": result.get("success") is True or isinstance(result.get("groups"), list)}

    async def publish_snapshot(self, operation: Callable[[], Awaitable[dict]], *, username: str, hub: Any) -> None:
        try:
            await self.execute(operation, username=username, hub=hub, publish=True)
        except Exception:
            LOGGER.warning("Watchlist refresh unavailable; resubscribe restores snapshot", exc_info=True)


def stream_for_app(app: Any) -> WatchlistStream:
    stream = getattr(app.state, "watchlist_stream", None)
    if stream is None:
        stream = WatchlistStream()
        app.state.watchlist_stream = stream
    return stream


async def push_watchlist_snapshot(app: Any, hub: Any, client_id: str, *, username: str) -> None:
    """Called only after authenticated subscribe acknowledgement on /ws."""
    from src.server.routes.account import _account_watchlist_request
    request = type("WatchlistSnapshotRequest", (), {
        "app": app, "state": type("State", (), {"request_id": None})(),
    })()
    try:
        snapshot = await _account_watchlist_request(
            request, "GET", "/account/watchlist", username=username)
    except Exception:
        await hub.send_direct(client_id, {"type": "error", "action": "subscribe",
            "topic": TOPIC, "code": "watchlist_snapshot_unavailable"})
        return
    await hub.send_direct(client_id, {"type": "event", "event": TOPIC, "payload": snapshot})
