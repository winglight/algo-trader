"""WebSocket gateway utilities used by the FastAPI backend."""

from __future__ import annotations

import asyncio
from fnmatch import fnmatchcase
import inspect
import json
import logging
from contextlib import suppress
import time
import uuid
from collections import defaultdict
from datetime import date, datetime, time as datetime_time, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable, Iterable, Mapping, MutableMapping, Sequence, TYPE_CHECKING

from fastapi import HTTPException, status
from fastapi.websockets import WebSocket
from starlette.requests import HTTPConnection
from starlette.websockets import WebSocketState, WebSocketDisconnect

from .browser_sessions import guard_browser_websocket
from .license import require_runtime_entitlement, require_service_license

from .market_subscriptions import MARKET_SYMBOL_TOPICS, parse_market_topic

LOGGER = logging.getLogger(__name__)

MARKET_DATA_BACKFILL_TOPIC_PREFIX = "market_data.backfill"
STRATEGY_SPEC_RUNTIME_TOPIC_PREFIX = "strategy_spec.runtime"
GLOBAL_HALT_TOPIC = "risk.global_halt"

_DYNAMIC_TOPIC_BASE_PREFIXES = frozenset(
    {MARKET_DATA_BACKFILL_TOPIC_PREFIX, STRATEGY_SPEC_RUNTIME_TOPIC_PREFIX, GLOBAL_HALT_TOPIC}
)
_FRONTEND_BROADCAST_MIN_INTERVAL_SECONDS: Mapping[str, float] = {
    "positions.pricing": 10.0,
    "risk.exit.summary": 10.0,
}

__all__ = [
    "WebSocketHub",
    "forward_redis_events",
    "RedisForwarderStatus",
    "MARKET_DATA_BACKFILL_TOPIC_PREFIX",
]


def _contains_combination_snapshot(message: Mapping[str, Any]) -> bool:
    payload = message.get("payload")
    return (message.get("event") == "strategy_spec.reports"
            and isinstance(payload, Mapping) and "combination" in payload)


def _require_combination_snapshot_access(websocket: WebSocket) -> None:
    # Match the reports GET gateway, without retaining its request-scoped license
    # snapshot for the lifetime of a socket. Every send must see revocation.
    connection = HTTPConnection({**websocket.scope, "state": {}})
    require_service_license(connection, "strategy_spec")
    require_runtime_entitlement(connection, "local_trading.reports.enabled")


class WebSocketHub:
    """Manage WebSocket clients, subscriptions and event fan-out."""

    def __init__(self, *, allowed_topics: Iterable[str] | None = None) -> None:
        self._clients: MutableMapping[str, WebSocket] = {}
        self._metadata: MutableMapping[str, dict[str, Any]] = {}
        self._subscriptions: MutableMapping[str, set[str]] = defaultdict(set)
        self._lock = asyncio.Lock()
        allowed_exact, allowed_bases, allowed_prefixes = self._normalize_allowed_topics(
            allowed_topics
        )
        self._allowed_topics = allowed_exact
        self._allowed_topic_bases = allowed_bases
        self._allowed_topic_prefixes = allowed_prefixes
        self._broadcast_listeners: set[
            Callable[[str, Any], Awaitable[None] | None]
        ] = set()
        self._subscription_listeners: set[
            Callable[[str], Awaitable[None] | None]
        ] = set()
        self._disconnect_listeners: set[
            Callable[[str], Awaitable[None] | None]
        ] = set()
        self._last_frontend_broadcast_at: dict[str, float] = {}
        self._pending_frontend_broadcasts: dict[str, tuple[Any, bool]] = {}
        self._pending_frontend_broadcast_tasks: dict[str, asyncio.Task[None]] = {}

    @staticmethod
    def _normalize_allowed_topics(
        topics: Iterable[str] | None,
    ) -> tuple[
        frozenset[str] | None,
        frozenset[str] | None,
        frozenset[str] | None,
    ]:
        if topics is None:
            return None, None, None
        normalized: set[str] = set()
        base_topics: set[str] = set()
        dynamic_prefixes: set[str] = set()
        for topic in topics:
            if not isinstance(topic, str):
                continue
            candidate = topic.strip()
            if not candidate:
                continue
            normalized.add(candidate)
            parsed = parse_market_topic(candidate)
            if (
                parsed is not None
                and parsed.symbol is None
                and parsed.base in MARKET_SYMBOL_TOPICS
            ):
                base_topics.add(parsed.base)
            if _is_dynamic_topic_prefix(candidate):
                dynamic_prefixes.add(candidate)
        return (
            frozenset(normalized),
            frozenset(base_topics) if base_topics else None,
            frozenset(dynamic_prefixes) if dynamic_prefixes else None,
        )

    def set_allowed_topics(self, topics: Iterable[str] | None) -> None:
        """Update the collection of topics clients are allowed to subscribe to."""

        allowed_exact, allowed_bases, allowed_prefixes = self._normalize_allowed_topics(topics)
        self._allowed_topics = allowed_exact
        self._allowed_topic_bases = allowed_bases
        self._allowed_topic_prefixes = allowed_prefixes

    def _filter_topics(self, topics: Any) -> tuple[list[str], list[str]]:
        normalized = _normalize_topics(topics)
        if not normalized:
            return [], []
        allowed = self._allowed_topics
        allowed_bases = self._allowed_topic_bases
        allowed_prefixes = self._allowed_topic_prefixes
        if allowed is None:
            return normalized, []
        valid: list[str] = []
        rejected: list[str] = []
        for topic in normalized:
            if topic in allowed:
                valid.append(topic)
                continue
            if allowed_bases:
                parsed = parse_market_topic(topic)
                if parsed is not None and parsed.base in allowed_bases:
                    valid.append(topic)
                    continue
            if allowed_prefixes and _matches_dynamic_prefix(topic, allowed_prefixes):
                valid.append(topic)
                continue
            rejected.append(topic)
        return valid, rejected

    async def register_client(
        self, client_id: str, websocket: WebSocket, *, user: Mapping[str, Any] | None = None
    ) -> None:
        """Register a newly connected WebSocket client."""

        replaced = False
        async with self._lock:
            if client_id in self._clients:
                LOGGER.debug("Replacing existing WebSocket client: %s", client_id)
                await self._disconnect_locked(client_id)
                replaced = True
            self._clients[client_id] = websocket
            self._metadata[client_id] = dict(user or {})
        if replaced:
            await self._notify_disconnect(client_id)
        LOGGER.debug("Registered WebSocket client %s with topics %s", client_id, await self.list_subscriptions(client_id))

    async def unregister_client(self, client_id: str) -> None:
        """Remove a WebSocket client from the hub."""

        removed_topics: list[str] = []
        async with self._lock:
            if client_id not in self._clients:
                LOGGER.debug("Skipping unregister; client not found: %s", client_id)
                return
            removed_topics = [
                topic
                for topic, subscribers in self._subscriptions.items()
                if client_id in subscribers
            ]
            await self._disconnect_locked(client_id)
        await self._notify_subscription_change(removed_topics)
        await self._notify_disconnect(client_id)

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
            LOGGER.debug("Client %s subscribed to topics: %s", client_id, ", ".join(sorted(normalized)))
            await self._notify_subscription_change(normalized)
        return normalized

    async def unsubscribe(self, client_id: str, topics: Iterable[str] | None = None) -> list[str]:
        """Unsubscribe the client from the provided topics or from all topics."""

        if topics is None:
            async with self._lock:
                removed = list(self._collect_and_remove(client_id))
            if removed:
                LOGGER.debug("Client %s unsubscribed from all topics: %s", client_id, ", ".join(sorted(removed)))
                await self._notify_subscription_change(removed)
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
            LOGGER.debug("Client %s unsubscribed from topics: %s", client_id, ", ".join(sorted(normalized)))
            await self._notify_subscription_change(normalized)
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

    def has_subscribers(self, event_type: str) -> bool:
        """Return whether at least one client is subscribed to an event topic."""

        subscribers = self._subscriptions.get(event_type)
        return bool(subscribers)

    def add_subscription_listener(
        self,
        listener: Callable[[str], Awaitable[None] | None],
    ) -> None:
        self._subscription_listeners.add(listener)

    def remove_subscription_listener(
        self,
        listener: Callable[[str], Awaitable[None] | None],
    ) -> None:
        self._subscription_listeners.discard(listener)

    async def _notify_subscription_change(self, topics: Iterable[str]) -> None:
        changed_topics = tuple(dict.fromkeys(str(topic) for topic in topics if topic))
        if not changed_topics:
            return
        listeners = tuple(self._subscription_listeners)
        if not listeners:
            return
        for topic in changed_topics:
            for listener in listeners:
                try:
                    result = listener(topic)
                    if inspect.isawaitable(result):
                        await result
                except Exception:
                    LOGGER.exception("WebSocket subscription listener failed for %s", topic)

    async def broadcast(self, event_type: str, payload: Any, *, include_metadata: bool = False) -> None:
        """Broadcast an event payload to all subscribers of ``event_type``."""

        if self._should_throttle_frontend_broadcast(event_type):
            if await self._queue_throttled_frontend_broadcast(
                event_type,
                payload,
                include_metadata=include_metadata,
            ):
                return

        await self._broadcast_now(event_type, payload, include_metadata=include_metadata)

    async def broadcast_to_user(
        self,
        event_type: str,
        payload: Any,
        *,
        username: str,
        require_authenticated: bool = False,
    ) -> None:
        """Broadcast an event only to subscribed clients owned by ``username``."""

        async with self._lock:
            recipients = [
                (client_id, self._clients.get(client_id))
                for client_id in self._subscriptions.get(event_type, set())
                if str(self._metadata.get(client_id, {}).get("username") or "")
                == username
                and (not require_authenticated or self._metadata.get(client_id, {}).get("anonymous") is False)
            ]
        message = {
            "type": "event",
            "event": event_type,
            "payload": payload,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._dispatch(recipients, message)

    def _should_throttle_frontend_broadcast(self, event_type: str) -> bool:
        return event_type in _FRONTEND_BROADCAST_MIN_INTERVAL_SECONDS

    async def _queue_throttled_frontend_broadcast(
        self,
        event_type: str,
        payload: Any,
        *,
        include_metadata: bool,
    ) -> bool:
        interval = _FRONTEND_BROADCAST_MIN_INTERVAL_SECONDS.get(event_type)
        if interval is None or interval <= 0:
            return False
        now = time.monotonic()
        last_sent_at = self._last_frontend_broadcast_at.get(event_type)
        if last_sent_at is None or now - last_sent_at >= interval:
            self._last_frontend_broadcast_at[event_type] = now
            return False

        self._pending_frontend_broadcasts[event_type] = (payload, include_metadata)
        existing = self._pending_frontend_broadcast_tasks.get(event_type)
        if existing is None or existing.done():
            delay = max(0.0, interval - (now - last_sent_at))
            self._pending_frontend_broadcast_tasks[event_type] = asyncio.create_task(
                self._flush_throttled_frontend_broadcast(event_type, delay),
                name=f"websocket-throttled-broadcast:{event_type}",
            )
        return True

    async def _flush_throttled_frontend_broadcast(self, event_type: str, delay: float) -> None:
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            pending = self._pending_frontend_broadcasts.pop(event_type, None)
            if pending is None:
                return
            payload, include_metadata = pending
            self._last_frontend_broadcast_at[event_type] = time.monotonic()
            await self._broadcast_now(event_type, payload, include_metadata=include_metadata)
        finally:
            task = self._pending_frontend_broadcast_tasks.get(event_type)
            if task is asyncio.current_task():
                self._pending_frontend_broadcast_tasks.pop(event_type, None)

    async def _broadcast_now(self, event_type: str, payload: Any, *, include_metadata: bool = False) -> None:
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
        LOGGER.debug(
            "Broadcasting event %s to %d recipients", event_type, len(recipients)
        )
        LOGGER.debug("Broadcast payload for %s: %s", event_type, payload)
        if include_metadata:
            message["meta"] = metadata
        listeners = tuple(self._broadcast_listeners)
        for listener in listeners:
            try:
                result = listener(event_type, payload)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                LOGGER.exception("WebSocket broadcast listener failed for %s", event_type)
        await self._dispatch(recipients, message)

    def add_broadcast_listener(
        self, listener: Callable[[str, Any], Awaitable[None] | None]
    ) -> None:
        self._broadcast_listeners.add(listener)

    def remove_broadcast_listener(
        self, listener: Callable[[str, Any], Awaitable[None] | None]
    ) -> None:
        self._broadcast_listeners.discard(listener)

    def add_disconnect_listener(
        self, listener: Callable[[str], Awaitable[None] | None]
    ) -> None:
        self._disconnect_listeners.add(listener)

    def remove_disconnect_listener(
        self, listener: Callable[[str], Awaitable[None] | None]
    ) -> None:
        self._disconnect_listeners.discard(listener)

    async def _notify_disconnect(self, client_id: str) -> None:
        listeners = tuple(self._disconnect_listeners)
        for listener in listeners:
            try:
                result = listener(client_id)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                LOGGER.exception(
                    "WebSocket disconnect listener failed for %s",
                    client_id,
                )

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

    async def close_invalid_browser_clients(self) -> None:
        async with self._lock:
            clients = list(self._clients.items())
        for client_id, websocket in clients:
            if not await guard_browser_websocket(websocket, force=True):
                await self.unregister_client(client_id)

    async def _safe_send(self, client_id: str, websocket: WebSocket, message: Mapping[str, Any]) -> None:
        from .trading_views import trading_event
        message = trading_event(message)
        if message is None:
            return
        if not await guard_browser_websocket(websocket):
            await self.unregister_client(client_id)
            return
        if _contains_combination_snapshot(message):
            try:
                # License reads/lease refresh use synchronous I/O, as for GET.
                await asyncio.to_thread(_require_combination_snapshot_access, websocket)
            except HTTPException:
                return
            except Exception:
                LOGGER.warning("Unable to authorize report snapshot for client %s", client_id)
                return
        try:
            await websocket.send_json(_json_safe(message))
        except RuntimeError as exc:
            LOGGER.debug(
                "Ignoring WebSocket send error for %s: %s",
                client_id,
                exc,
            )
        except WebSocketDisconnect as exc:  # pragma: no cover - disconnects are expected lifecycle events
            LOGGER.debug(
                "WebSocket disconnected while sending to %s: %s (%s)",
                client_id,
                exc,
                type(exc).__name__,
            )
            await self.unregister_client(client_id)
        except Exception as exc:  # pragma: no cover - network failures are environment specific
            LOGGER.warning(
                "Failed to send WebSocket message to %s: %s (%s)",
                client_id,
                exc,
                type(exc).__name__,
            )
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


def _json_safe(value: Any) -> Any:
    """Convert values that are not natively JSON serialisable."""

    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (date, datetime_time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (set, frozenset)):
        return [_json_safe(item) for item in value]
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_json_safe(item) for item in value]
    return str(value)


def _is_dynamic_topic_prefix(candidate: str) -> bool:
    for base in _DYNAMIC_TOPIC_BASE_PREFIXES:
        if candidate == base or candidate.endswith(f".{base}"):
            return True
    return False


def _matches_dynamic_prefix(topic: str, prefixes: Iterable[str]) -> bool:
    for prefix in prefixes:
        if topic == prefix or topic.startswith(f"{prefix}."):
            return True
    return False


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


class RedisForwarderStatus:
    """Track Redis Pub/Sub forwarding health for readiness reporting."""

    def __init__(self, *, max_failures: int = 5) -> None:
        self.max_failures = max(max_failures, 1)
        self.failures: int = 0
        self.connected: bool = False
        self.last_error: str | None = None

    def mark_connected(self) -> None:
        self.connected = True
        self.failures = 0
        self.last_error = None

    def mark_failure(self, exc: Exception | None = None) -> None:
        self.connected = False
        self.failures += 1
        if exc is not None:
            self.last_error = str(exc)

    def mark_stopped(self) -> None:
        self.connected = False

    def should_halt(self) -> bool:
        return self.failures >= self.max_failures

    def snapshot(self) -> dict[str, object]:
        return {
            "connected": self.connected,
            "failures": self.failures,
            "last_error": self.last_error,
            "max_failures": self.max_failures,
        }


async def forward_redis_events(
    redis_manager: "RedisClientManager",
    hub: WebSocketHub,
    channels: Iterable[str],
    *,
    stop_event: asyncio.Event | None = None,
    channel_prefix: str = "",
    listen_timeout: float = 1.0,
    channel_mappings: Mapping[str, Any] | None = None,
    event_hook: Callable[
        [str, Any], Awaitable[bool | None] | bool | None
    ] | None = None,
    heartbeat_interval: float = 30.0,
    max_reconnect_backoff: float = 30.0,
    status: RedisForwarderStatus | None = None,
) -> None:
    """Listen to Redis Pub/Sub channels and forward events to WebSocket clients."""

    channels = tuple(ch for ch in channels if ch)
    if not channels:
        LOGGER.debug("No Redis channels configured for WebSocket forwarding")
        return

    pubsub = None
    heartbeat_task: asyncio.Task | None = None
    backoff_delay = 0.5

    async def _cleanup_pubsub() -> None:
        nonlocal pubsub, heartbeat_task
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            with suppress(asyncio.CancelledError):
                try:
                    await heartbeat_task
                except Exception as exc:
                    LOGGER.debug(
                        "Redis Pub/Sub heartbeat cleanup encountered an error: %s", exc
                    )
            heartbeat_task = None
        if pubsub is None:
            return
        try:
            await pubsub.punsubscribe(*channels)
        except Exception:
            pass
        try:
            close_fn = getattr(pubsub, "close", None)
            if close_fn is not None:
                result = close_fn()
                if asyncio.iscoroutine(result):
                    await result
        except Exception:
            pass
        finally:
            pubsub = None
            try:
                release_fn = getattr(redis_manager, "close_pubsub_client", None)
                if callable(release_fn):
                    await release_fn()
            except Exception:
                pass

    async def _sleep_backoff(delay: float) -> None:
        try:
            if stop_event is not None:
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
            else:
                await asyncio.shield(asyncio.sleep(delay))
        except asyncio.TimeoutError:
            return

    async def _blocking_message():
        read = asyncio.create_task(pubsub.get_message(ignore_subscribe_messages=True, timeout=None))
        stopped = asyncio.create_task(stop_event.wait()) if stop_event is not None else None
        tasks = {read} | ({stopped} if stopped is not None else set())
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            return read.result() if read.done() else None
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _start_heartbeat(current_pubsub: Any) -> asyncio.Task | None:
        ping = getattr(current_pubsub, "ping", None)
        if not callable(ping):
            return None

        async def _beat() -> None:
            while stop_event is None or not stop_event.is_set():
                try:
                    result = ping()
                    if inspect.isawaitable(result):
                        await result
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # pragma: no cover - network dependent
                    LOGGER.debug("Redis Pub/Sub heartbeat failed: %s", exc)
                    raise
                await _sleep_backoff(heartbeat_interval)

        return asyncio.create_task(_beat())

    while stop_event is None or not stop_event.is_set():
        try:
            get_pubsub_client = getattr(redis_manager, "get_pubsub_client", None)
            if callable(get_pubsub_client):
                redis = await get_pubsub_client()
            else:
                redis = await redis_manager.get_client()
        except Exception as exc:
            LOGGER.error("Unable to obtain Redis client for WebSocket forwarding: %s", exc)
            status and status.mark_failure(exc)
            from ati_shared_sdk.common.event_consumers import transport_failure
            if not transport_failure(exc) and not _is_transport_closed_error(exc):
                break
            if status and status.should_halt():
                break
            backoff_delay = min(backoff_delay * 2, max_reconnect_backoff)
            await _sleep_backoff(backoff_delay)
            continue

        pubsub = redis.pubsub()
        await pubsub.psubscribe(*channels)
        status and status.mark_connected()
        LOGGER.info(
            "Forwarding Redis events for channel patterns: %s", ", ".join(channels)
        )

        heartbeat_task = await _start_heartbeat(pubsub)
        backoff_delay = 0.5

        try:
            listen_fn = getattr(pubsub, "listen", None)
            if callable(listen_fn):
                async for message in listen_fn():
                    if stop_event is not None and stop_event.is_set():
                        break

                    message_type = message.get("type")
                    if message_type not in {"message", "pmessage"}:
                        continue

                    channel_raw = message.get("channel")
                    pattern_raw = message.get("pattern")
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
                    targets = _filter_unsubscribed_market_targets(hub, targets)
                    if not targets:
                        continue

                    payload = _decode_payload(data_raw)
                    for target in targets:
                        LOGGER.debug(
                            "Forwarding Redis event %s (pattern %s) to WebSocket topic %s",
                            raw_event_type,
                            _decode_channel(pattern_raw),
                            target,
                        )
                        normalized_payload = _ensure_market_payload_normalized(target, payload)
                        LOGGER.debug("Redis payload for %s: %s", target, normalized_payload)
                        should_broadcast = True
                        if event_hook is not None:
                            try:
                                hook_result = event_hook(target, normalized_payload)
                                if inspect.isawaitable(hook_result):
                                    hook_result = await hook_result
                                if hook_result is False:
                                    should_broadcast = False
                            except Exception:
                                LOGGER.exception(
                                    "Event hook failed while processing topic %s", target
                                )
                        if not should_broadcast:
                            continue
                        await hub.broadcast(target, normalized_payload)
            else:
                while stop_event is None or not stop_event.is_set():
                    try:
                        message = await _blocking_message()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        if _is_pubsub_timeout_error(exc):
                            continue
                        status and status.mark_failure(exc)
                        if _is_transport_closed_error(exc):
                            LOGGER.debug("Redis Pub/Sub transport closed: %s", exc)
                        else:
                            LOGGER.warning("Error while reading from Redis Pub/Sub: %s", exc)
                        raise

                    if not message:
                        continue

                    channel_raw = message.get("channel")
                    pattern_raw = message.get("pattern")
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
                    targets = _filter_unsubscribed_market_targets(hub, targets)
                    if not targets:
                        continue

                    payload = _decode_payload(data_raw)
                    for target in targets:
                        LOGGER.debug(
                            "Forwarding Redis event %s (pattern %s) to WebSocket topic %s",
                            raw_event_type,
                            _decode_channel(pattern_raw),
                            target,
                        )
                        normalized_payload = _ensure_market_payload_normalized(target, payload)
                        LOGGER.debug("Redis payload for %s: %s", target, normalized_payload)
                        should_broadcast = True
                        if event_hook is not None:
                            try:
                                hook_result = event_hook(target, normalized_payload)
                                if inspect.isawaitable(hook_result):
                                    hook_result = await hook_result
                                if hook_result is False:
                                    should_broadcast = False
                            except Exception:
                                LOGGER.exception(
                                    "Event hook failed while processing topic %s", target
                                )
                        if not should_broadcast:
                            continue
                        await hub.broadcast(target, normalized_payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if _is_pubsub_timeout_error(exc):
                continue
            status and status.mark_failure(exc)
            from ati_shared_sdk.common.event_consumers import transport_failure
            if not transport_failure(exc) and not _is_transport_closed_error(exc):
                LOGGER.exception('Redis forwarding source rejected; awaiting explicit restart')
                break
            if _is_transport_closed_error(exc):
                LOGGER.debug("Redis Pub/Sub transport closed: %s", exc)
            else:
                LOGGER.warning("Error while reading from Redis Pub/Sub: %s", exc)
            # fall through to cleanup and reconnect
        finally:
            await _cleanup_pubsub()

        ensure_connected = getattr(redis_manager, "ensure_connected", None)
        if callable(ensure_connected):
            with suppress(Exception):
                await ensure_connected()

        if status and status.should_halt():
            LOGGER.error(
                "Stopping Redis Pub/Sub forwarding after %s consecutive failures",
                status.failures,
            )
            break

        backoff_delay = min(backoff_delay * 2, max_reconnect_backoff)
        await _sleep_backoff(backoff_delay)

    if status is not None:
        status.mark_stopped()
    LOGGER.info("Stopped forwarding Redis events for channel patterns: %s", ", ".join(channels))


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


def _is_transport_closed_error(exc: BaseException) -> bool:
    msg = str(exc)
    if (
        "handler is closed" in msg
        or "unable to perform operation" in msg
        or "Connection closed by server" in msg
    ):
        return True
    if isinstance(exc, (ConnectionError, BrokenPipeError, ConnectionResetError)):
        return True
    return False


def _is_pubsub_timeout_error(exc: BaseException) -> bool:
    text = str(exc).strip().lower()
    if "timeout reading from redis" in text:
        return True
    if isinstance(exc, TimeoutError):
        return True
    return False


def _ensure_market_payload_normalized(event_type: str, payload: Any) -> Any:
    parsed_event = parse_market_topic(event_type)
    base_event = parsed_event.base if parsed_event is not None else event_type
    if base_event not in {
        "market.ticker",
        "market.price.latest",
        "market.dom",
        "market.depth",
        "market.bar",
    }:
        return payload
    if not isinstance(payload, Mapping):
        return payload
    if base_event in {"market.ticker", "market.price.latest"}:
        normalized = _normalize_ticker_payload(payload)
    elif base_event in {"market.dom", "market.depth"}:
        normalized = _normalize_dom_payload(payload)
    else:
        normalized = _normalize_bar_payload(payload)
    if (
        parsed_event is not None
        and parsed_event.symbol
        and isinstance(normalized, Mapping)
    ):
        result = dict(normalized)
        result["symbol"] = parsed_event.symbol
        return result
    return normalized


def _clean_metadata(metadata: Any) -> dict[str, Any] | None:
    if not isinstance(metadata, Mapping):
        return None
    return dict(metadata)


def _normalize_ticker_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {key: payload[key] for key in payload.keys()}

    result.pop("price_scale", None)
    result.pop("price_scale_source", None)
    result.pop("legacy_price_payload", None)

    for field in ("bid", "ask", "last", "close", "open", "high", "low"):
        numeric = _coerce_float(payload.get(field))
        if numeric is not None:
            result[field] = numeric
        elif field in result:
            result.pop(field, None)

    best_bid = _normalize_price_entry(payload.get("best_bid"))
    if best_bid is not None:
        result["best_bid"] = best_bid
    elif "best_bid" in result:
        result.pop("best_bid")

    best_ask = _normalize_price_entry(payload.get("best_ask"))
    if best_ask is not None:
        result["best_ask"] = best_ask
    elif "best_ask" in result:
        result.pop("best_ask")

    mid_price = _compute_mid_from_levels(best_bid, best_ask)
    if mid_price is None:
        mid_price = _coerce_float(payload.get("mid_price"))
    if mid_price is not None:
        result["mid_price"] = mid_price
    elif "mid_price" in result:
        result.pop("mid_price")

    spread = _compute_spread_from_levels(best_bid, best_ask)
    if spread is None:
        spread = _coerce_float(payload.get("spread"))
    if spread is not None:
        result["spread"] = spread
    elif "spread" in result:
        result.pop("spread")

    metadata = _clean_metadata(payload.get("metadata"))
    if metadata is not None:
        metadata.pop("price_scale", None)
        metadata.pop("price_scale_source", None)
        metadata.pop("legacy_price_payload", None)
        if metadata:
            result["metadata"] = metadata
        else:
            result.pop("metadata", None)
    else:
        result.pop("metadata", None)

    return result


def _normalize_dom_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {key: payload[key] for key in payload.keys()}

    bids_raw = payload.get("bids")
    bids: list[dict[str, Any]] = []
    if isinstance(bids_raw, Sequence):
        for level in bids_raw:
            normalized = _normalize_dom_level(level)
            if normalized is not None:
                bids.append(normalized)
    result["bids"] = bids

    asks_raw = payload.get("asks")
    asks: list[dict[str, Any]] = []
    if isinstance(asks_raw, Sequence):
        for level in asks_raw:
            normalized = _normalize_dom_level(level)
            if normalized is not None:
                asks.append(normalized)
    result["asks"] = asks

    best_bid = bids[0] if bids else None
    best_ask = asks[0] if asks else None
    if best_bid is not None:
        result["best_bid"] = best_bid
    else:
        result.pop("best_bid", None)
    if best_ask is not None:
        result["best_ask"] = best_ask
    else:
        result.pop("best_ask", None)

    mid_price = _compute_mid_from_levels(best_bid, best_ask)
    if mid_price is None:
        mid_price = _coerce_float(payload.get("mid_price"))
    if mid_price is not None:
        result["mid_price"] = mid_price
    else:
        result.pop("mid_price", None)

    spread = _compute_spread_from_levels(best_bid, best_ask)
    if spread is None:
        spread = _coerce_float(payload.get("spread"))
    if spread is not None:
        result["spread"] = spread
    else:
        result.pop("spread", None)

    total_bid = sum(level.get("size", 0.0) for level in bids)
    total_ask = sum(level.get("size", 0.0) for level in asks)
    result["total_bid_size"] = total_bid
    result["total_ask_size"] = total_ask
    result["depth"] = max(len(bids), len(asks))

    result.pop("price_scale", None)
    result.pop("price_scale_source", None)
    result.pop("legacy_price_payload", None)
    metadata = _clean_metadata(payload.get("metadata"))
    if metadata is not None:
        metadata.pop("price_scale", None)
        metadata.pop("price_scale_source", None)
        metadata.pop("legacy_price_payload", None)
        if metadata:
            result["metadata"] = metadata
        else:
            result.pop("metadata", None)
    else:
        result.pop("metadata", None)

    return result


def _normalize_bar_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {key: payload[key] for key in payload.keys()}

    result.pop("price_scale", None)
    result.pop("price_scale_source", None)
    result.pop("legacy_price_payload", None)

    bar_sequence = payload.get("bars")
    if isinstance(bar_sequence, Sequence):
        result["bars"] = [
            bar
            for record in bar_sequence
            if (bar := _normalize_bar_record(record)) is not None
        ]
    elif "bars" in result:
        result.pop("bars", None)

    single_bar = payload.get("bar")
    if isinstance(single_bar, Mapping):
        normalized = _normalize_bar_record(single_bar)
        if normalized is not None:
            result["bar"] = normalized
    elif "bar" in result:
        result.pop("bar", None)

    for field in ("open", "high", "low", "close", "wap"):
        numeric = _coerce_float(payload.get(field))
        if numeric is not None:
            result[field] = numeric
        elif field in result:
            result.pop(field, None)

    metadata = _clean_metadata(payload.get("metadata"))
    if metadata is not None:
        metadata.pop("price_scale", None)
        metadata.pop("price_scale_source", None)
        metadata.pop("legacy_price_payload", None)
        if metadata:
            result["metadata"] = metadata
        else:
            result.pop("metadata", None)
    else:
        result.pop("metadata", None)

    return result


def _normalize_dom_level(level: Any) -> dict[str, Any] | None:
    if not isinstance(level, Mapping):
        return None
    normalized: dict[str, Any] = {key: level[key] for key in level.keys()}
    price = _coerce_float(level.get("price"))
    if price is not None:
        normalized["price"] = price
    elif "price" in normalized:
        normalized.pop("price")
    size = _coerce_float(level.get("size"))
    if size is not None:
        normalized["size"] = size
    elif "size" in normalized:
        normalized.pop("size")
    return normalized


def _normalize_price_entry(entry: Any) -> dict[str, Any] | None:
    if not isinstance(entry, Mapping):
        return None
    normalized: dict[str, Any] = {key: entry[key] for key in entry.keys()}
    price = _coerce_float(entry.get("price"))
    if price is not None:
        normalized["price"] = price
    elif "price" in normalized:
        normalized.pop("price")
    size = _coerce_float(entry.get("size"))
    if size is not None:
        normalized["size"] = size
    elif "size" in normalized:
        normalized.pop("size")
    return normalized


def _normalize_bar_record(record: Any) -> dict[str, Any] | None:
    if not isinstance(record, Mapping):
        return None
    normalized: dict[str, Any] = {key: record[key] for key in record.keys()}
    for field in ("open", "high", "low", "close", "wap"):
        numeric = _coerce_float(record.get(field))
        if numeric is not None:
            normalized[field] = numeric
        elif field in normalized:
            normalized.pop(field)
    return normalized


def _compute_mid_from_levels(
    bid: Mapping[str, Any] | None, ask: Mapping[str, Any] | None
) -> float | None:
    bid_price = _extract_price(bid)
    ask_price = _extract_price(ask)
    if bid_price is None and ask_price is None:
        return None
    if bid_price is None:
        return ask_price
    if ask_price is None:
        return bid_price
    return (bid_price + ask_price) / 2.0


def _compute_spread_from_levels(
    bid: Mapping[str, Any] | None, ask: Mapping[str, Any] | None
) -> float | None:
    bid_price = _extract_price(bid)
    ask_price = _extract_price(ask)
    if bid_price is None or ask_price is None:
        return None
    return ask_price - bid_price


def _extract_price(entry: Any) -> float | None:
    if isinstance(entry, Mapping):
        return _coerce_float(entry.get("price"))
    return _coerce_float(entry)


def _coerce_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None

def _resolve_event_targets(
    event_type: str,
    raw_event_type: str,
    channel_mappings: Mapping[str, Any] | None,
) -> tuple[str, ...]:
    parsed_event = parse_market_topic(event_type)
    base_event = parsed_event.base if parsed_event is not None else event_type
    symbol_suffix = ""
    if parsed_event is not None and parsed_event.symbol:
        symbol_suffix = f"-{parsed_event.symbol}"

    if channel_mappings:
        for key in (event_type, base_event, raw_event_type):
            mapping = channel_mappings.get(key)
            if mapping is None:
                continue
            candidates: Iterable[str]
            if isinstance(mapping, str):
                candidates = (mapping,)
            elif isinstance(mapping, Iterable):
                candidates = mapping
            else:
                continue
            targets: list[str] = []
            for item in candidates:
                if not isinstance(item, str):
                    continue
                candidate = item.strip()
                if not candidate:
                    continue
                parsed_target = parse_market_topic(candidate)
                if symbol_suffix and (
                    parsed_target is None or parsed_target.symbol is None
                ):
                    targets.append(f"{candidate}{symbol_suffix}")
                else:
                    targets.append(candidate)
            if targets:
                return tuple(targets)
        for pattern, mapping in channel_mappings.items():
            if "*" not in pattern or not fnmatchcase(raw_event_type, pattern):
                continue
            candidates: Iterable[str]
            if isinstance(mapping, str):
                candidates = (mapping,)
            elif isinstance(mapping, Iterable):
                candidates = mapping
            else:
                continue
            targets = [
                item.strip()
                for item in candidates
                if isinstance(item, str) and item.strip()
            ]
            if targets:
                return tuple(targets)
    targets = [event_type]
    if raw_event_type and raw_event_type != event_type:
        targets.append(raw_event_type)
    return tuple(targets)


def _filter_unsubscribed_market_targets(
    hub: WebSocketHub,
    targets: Iterable[str],
) -> tuple[str, ...]:
    filtered: list[str] = []
    seen: set[str] = set()
    for target in targets:
        parsed = parse_market_topic(target)
        if parsed is not None and parsed.base in MARKET_SYMBOL_TOPICS:
            if hub.has_subscribers(target) and target not in seen:
                filtered.append(target)
                seen.add(target)
            if (
                parsed.symbol is not None
                and hub.has_subscribers(parsed.base)
                and parsed.base not in seen
            ):
                filtered.append(parsed.base)
                seen.add(parsed.base)
            continue
        if target not in seen:
            filtered.append(target)
            seen.add(target)
    return tuple(filtered)

if TYPE_CHECKING:  # pragma: no cover - used only for type checking
    from ati_shared_sdk.redis_client.manager import RedisClientManager

