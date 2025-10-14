"""WebSocket gateway utilities used by the FastAPI backend."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict
from datetime import datetime, timezone
from importlib.util import find_spec
from typing import Any, Iterable, Mapping, MutableMapping

from fastapi import status
from fastapi.websockets import WebSocket
from starlette.websockets import WebSocketState

from .security import InvalidTokenError, parse_authorization_header, verify_token

LOGGER = logging.getLogger(__name__)

__all__ = ["WebSocketHub", "forward_redis_events", "authenticate_websocket"]


class WebSocketHub:
    """Manage WebSocket clients, subscriptions and event fan-out."""

    def __init__(self, *, allowed_topics: Iterable[str] | None = None) -> None:
        self._clients: MutableMapping[str, WebSocket] = {}
        self._metadata: MutableMapping[str, dict[str, Any]] = {}
        self._subscriptions: MutableMapping[str, set[str]] = defaultdict(set)
        self._lock = asyncio.Lock()
        self._allowed_topics = self._normalize_allowed_topics(allowed_topics)

    @staticmethod
    def _normalize_allowed_topics(
        topics: Iterable[str] | None,
    ) -> frozenset[str] | None:
        if topics is None:
            return None
        normalized: set[str] = set()
        for topic in topics:
            if not isinstance(topic, str):
                continue
            candidate = topic.strip()
            if candidate:
                normalized.add(candidate)
        return frozenset(normalized)

    def set_allowed_topics(self, topics: Iterable[str] | None) -> None:
        """Update the collection of topics clients are allowed to subscribe to."""

        self._allowed_topics = self._normalize_allowed_topics(topics)

    def _filter_topics(self, topics: Any) -> tuple[list[str], list[str]]:
        normalized = _normalize_topics(topics)
        if not normalized:
            return [], []
        allowed = self._allowed_topics
        if allowed is None:
            return normalized, []
        valid: list[str] = []
        rejected: list[str] = []
        for topic in normalized:
            if topic in allowed:
                valid.append(topic)
            else:
                rejected.append(topic)
        return valid, rejected

    async def register_client(
        self, client_id: str, websocket: WebSocket, *, user: Mapping[str, Any] | None = None
    ) -> None:
        """Register a newly connected WebSocket client."""

        async with self._lock:
            if client_id in self._clients:
                LOGGER.debug("Replacing existing WebSocket client: %s", client_id)
                await self._disconnect_locked(client_id)
            self._clients[client_id] = websocket
            self._metadata[client_id] = dict(user or {})
        LOGGER.info("Registered WebSocket client %s with topics %s", client_id, await self.list_subscriptions(client_id))

    async def unregister_client(self, client_id: str) -> None:
        """Remove a WebSocket client from the hub."""

        async with self._lock:
            if client_id not in self._clients:
                LOGGER.warning("Attempted to unregister unknown WebSocket client: %s", client_id)
            await self._disconnect_locked(client_id)

    async def _disconnect_locked(self, client_id: str) -> None:
        websocket = self._clients.pop(client_id, None)
        self._metadata.pop(client_id, None)
        for topic, subscribers in list(self._subscriptions.items()):
            subscribers.discard(client_id)
            if not subscribers:
                self._subscriptions.pop(topic, None)
        if not websocket:
            return

        if websocket.client_state not in {WebSocketState.CONNECTED, WebSocketState.CONNECTING}:
            return

        if websocket.application_state == WebSocketState.DISCONNECTED:
            return

        try:
            await websocket.close(code=status.WS_1000_NORMAL_CLOSURE)
        except RuntimeError as exc:
            LOGGER.debug(
                "Ignoring WebSocket close error for %s: %s",
                client_id,
                exc,
            )
        except Exception as exc:  # pragma: no cover - defensive network cleanup
            LOGGER.warning("WebSocket close failed for %s: %s", client_id, exc)

    async def subscribe(self, client_id: str, topics: Iterable[str]) -> list[str]:
        """Subscribe the client to a collection of topics."""

        normalized, _ = self._filter_topics(topics)
        async with self._lock:
            for topic in normalized:
                self._subscriptions.setdefault(topic, set()).add(client_id)
        if normalized:
            LOGGER.info("Client %s subscribed to topics: %s", client_id, ", ".join(sorted(normalized)))
        return normalized

    async def unsubscribe(self, client_id: str, topics: Iterable[str] | None = None) -> list[str]:
        """Unsubscribe the client from the provided topics or from all topics."""

        if topics is None:
            async with self._lock:
                removed = list(self._collect_and_remove(client_id))
            if removed:
                LOGGER.info("Client %s unsubscribed from all topics: %s", client_id, ", ".join(sorted(removed)))
            return removed

        normalized, _ = self._filter_topics(topics)
        async with self._lock:
            for topic in normalized:
                subscribers = self._subscriptions.get(topic)
                if subscribers is None:
                    continue
                subscribers.discard(client_id)
                if not subscribers:
                    self._subscriptions.pop(topic, None)
        if normalized:
            LOGGER.info("Client %s unsubscribed from topics: %s", client_id, ", ".join(sorted(normalized)))
        return normalized

    def _collect_and_remove(self, client_id: str) -> Iterable[str]:
        for topic, subscribers in list(self._subscriptions.items()):
            if client_id in subscribers:
                subscribers.remove(client_id)
                if not subscribers:
                    self._subscriptions.pop(topic, None)
                yield topic

    async def list_subscriptions(self, client_id: str) -> list[str]:
        """Return the list of topics the client is subscribed to."""

        async with self._lock:
            topics = [topic for topic, subscribers in self._subscriptions.items() if client_id in subscribers]
        return sorted(topics)

    async def broadcast(self, event_type: str, payload: Any, *, include_metadata: bool = False) -> None:
        """Broadcast an event payload to all subscribers of ``event_type``."""

        async with self._lock:
            recipients = [
                (client_id, self._clients.get(client_id))
                for client_id in self._subscriptions.get(event_type, set())
            ]
            metadata = dict(self._metadata)
        message = {
            "type": "event",
            "event": event_type,
            "payload": payload,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        LOGGER.info(
            "Broadcasting event %s to %d recipients", event_type, len(recipients)
        )
        LOGGER.debug("Broadcast payload for %s: %s", event_type, payload)
        if include_metadata:
            message["meta"] = metadata
        await self._dispatch(recipients, message)

    async def send_direct(self, client_id: str, message: Mapping[str, Any]) -> None:
        """Send a message to a specific client if still connected."""

        async with self._lock:
            websocket = self._clients.get(client_id)
        if websocket is None:
            return
        await self._safe_send(client_id, websocket, dict(message))

    async def _dispatch(self, recipients: list[tuple[str, WebSocket | None]], message: Mapping[str, Any]) -> None:
        for client_id, websocket in recipients:
            if websocket is None:
                continue
            await self._safe_send(client_id, websocket, dict(message))

    async def _safe_send(self, client_id: str, websocket: WebSocket, message: Mapping[str, Any]) -> None:
        try:
            await websocket.send_json(message)
        except RuntimeError as exc:
            LOGGER.debug(
                "Ignoring WebSocket send error for %s: %s",
                client_id,
                exc,
            )
        except Exception as exc:  # pragma: no cover - network failures are environment specific
            LOGGER.warning("Failed to send WebSocket message to %s: %s", client_id, exc)
            await self.unregister_client(client_id)

    async def route_message(self, client_id: str, payload: Mapping[str, Any]) -> Mapping[str, Any] | None:
        """Process a message received from a client and return an optional response."""

        action = payload.get("action")
        if not isinstance(action, str):
            return {"type": "error", "message": "Action is required"}

        action = action.lower()
        if action == "subscribe":
            topics = payload.get("topics") or payload.get("topic")
            normalized, rejected = self._filter_topics(topics)
            if rejected:
                LOGGER.warning(
                    "Client %s attempted to subscribe to invalid topics: %s",
                    client_id,
                    ", ".join(sorted(rejected)),
                )
                return {
                    "type": "error",
                    "message": "Invalid topics requested: " + ", ".join(sorted(rejected)),
                }
            if not normalized:
                return {"type": "error", "message": "No topics provided"}
            subscribed = await self.subscribe(client_id, normalized)
            return {"type": "ack", "action": "subscribe", "topics": subscribed}
        if action == "unsubscribe":
            topics = payload.get("topics") or payload.get("topic")
            if topics is None:
                normalized = None
            else:
                normalized, rejected = self._filter_topics(topics)
                if rejected:
                    LOGGER.warning(
                        "Client %s attempted to unsubscribe from invalid topics: %s",
                        client_id,
                        ", ".join(sorted(rejected)),
                    )
                    return {
                        "type": "error",
                        "message": "Invalid topics requested: " + ", ".join(sorted(rejected)),
                    }
                if not normalized:
                    return {"type": "error", "message": "No topics provided"}
            removed = await self.unsubscribe(client_id, normalized)
            return {"type": "ack", "action": "unsubscribe", "topics": removed}
        if action == "list":
            subscriptions = await self.list_subscriptions(client_id)
            return {"type": "subscriptions", "topics": subscriptions}
        if action == "ping":
            return {"type": "pong", "timestamp": time.time()}
        return {"type": "error", "message": f"Unknown action: {action}"}

    def client_count(self) -> int:
        """Return the current number of connected clients."""

        return len(self._clients)


def _normalize_topics(topics: Any) -> list[str]:
    if isinstance(topics, str):
        topics = [topics]
    if not isinstance(topics, Iterable):
        return []
    normalized: list[str] = []
    seen: set[str] = set()
    for item in topics:
        if isinstance(item, str):
            candidate = item.strip()
            if candidate and candidate not in seen:
                seen.add(candidate)
                normalized.append(candidate)
    return normalized


async def authenticate_websocket(websocket: WebSocket, secret: str) -> tuple[str, dict[str, Any]]:
    """Authenticate the WebSocket connection using the JWT token."""

    raw_token = websocket.query_params.get("token")
    if isinstance(raw_token, str) and raw_token.lower().startswith("bearer "):
        raw_token = raw_token.split(" ", 1)[1]
    token = raw_token or parse_authorization_header(websocket.headers.get("Authorization"))
    if not token:
        raise InvalidTokenError("Authentication token missing")

    payload = verify_token(token, secret)
    username = payload.get("sub")
    if not isinstance(username, str) or not username:
        raise InvalidTokenError("Invalid token subject")

    roles = payload.get("roles")
    if not isinstance(roles, list):
        roles = []
    metadata = {"username": username, "roles": roles}
    return username, metadata


async def forward_redis_events(
    redis_manager: "RedisClientManager",
    hub: WebSocketHub,
    channels: Iterable[str],
    *,
    stop_event: asyncio.Event | None = None,
    channel_prefix: str = "",
    listen_timeout: float = 1.0,
    channel_mappings: Mapping[str, Any] | None = None,
) -> None:
    """Listen to Redis Pub/Sub channels and forward events to WebSocket clients."""

    channels = tuple(ch for ch in channels if ch)
    if not channels:
        LOGGER.debug("No Redis channels configured for WebSocket forwarding")
        return

    try:
        redis = await redis_manager.get_client()
    except Exception as exc:  # pragma: no cover - depends on redis installation
        LOGGER.error("Unable to obtain Redis client for WebSocket forwarding: %s", exc)
        return

    pubsub = redis.pubsub()
    await pubsub.subscribe(*channels)
    LOGGER.info("Forwarding Redis events for channels: %s", ", ".join(channels))

    try:
        while stop_event is None or not stop_event.is_set():
            try:
                message = await pubsub.get_message(  # type: ignore[call-arg]
                    ignore_subscribe_messages=True,
                    timeout=listen_timeout,
                )
            except asyncio.CancelledError:  # pragma: no cover - cooperative cancellation
                raise
            except Exception as exc:  # pragma: no cover - redis runtime errors
                LOGGER.warning("Error while reading from Redis Pub/Sub: %s", exc)
                await asyncio.sleep(0.5)
                continue

            if not message:
                continue

            channel_raw = message.get("channel")
            data_raw = message.get("data")
            raw_event_type = _decode_channel(channel_raw)
            event_type = raw_event_type
            if channel_prefix and event_type.startswith(channel_prefix):
                event_type = event_type[len(channel_prefix) :]

            targets = _resolve_event_targets(
                event_type,
                raw_event_type,
                channel_mappings,
            )

            payload = _decode_payload(data_raw)
            for target in targets:
                LOGGER.info(
                    "Forwarding Redis event %s to WebSocket topic %s", raw_event_type, target
                )
                LOGGER.debug("Redis payload for %s: %s", target, payload)
                await hub.broadcast(target, payload)
    finally:
        try:
            await pubsub.unsubscribe(*channels)
        finally:
            await pubsub.close()
        LOGGER.info("Stopped forwarding Redis events for channels: %s", ", ".join(channels))


def _decode_channel(channel: Any) -> str:
    if isinstance(channel, bytes):
        return channel.decode("utf-8", errors="ignore")
    return str(channel)


def _decode_payload(data: Any) -> Any:
    if isinstance(data, (bytes, bytearray)):
        text = data.decode("utf-8", errors="ignore")
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text
    return data


def _resolve_event_targets(
    event_type: str,
    raw_event_type: str,
    channel_mappings: Mapping[str, Any] | None,
) -> tuple[str, ...]:
    if channel_mappings:
        mapping = channel_mappings.get(event_type)
        if mapping is None and raw_event_type != event_type:
            mapping = channel_mappings.get(raw_event_type)
        if mapping is not None:
            if isinstance(mapping, str):
                candidate = mapping.strip()
                if candidate:
                    return (candidate,)
            elif isinstance(mapping, Iterable):
                targets: list[str] = []
                for item in mapping:
                    if not isinstance(item, str):
                        continue
                    candidate = item.strip()
                    if candidate:
                        targets.append(candidate)
                if targets:
                    return tuple(targets)
    return (event_type,)


# Import placed at end to avoid a hard dependency during type checking.
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - used only for type checking
    if find_spec("redis_client") is not None:
        from redis_client.manager import RedisClientManager
    else:  # pragma: no cover - fallback when executed as part of the src package
        from src.redis_client.manager import RedisClientManager
