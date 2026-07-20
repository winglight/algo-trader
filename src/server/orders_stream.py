"""Redis-backed order snapshot broadcaster for WebSocket clients."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime, timezone
import time
from typing import Any, Callable, Mapping, Sequence

from .orders import OrderServiceClient, OrderListResponse
from .websocket import WebSocketHub

try:  # pragma: no cover - optional dependency injection
    from ati_shared_sdk.redis_client.manager import RedisClientManager
    from ati_shared_sdk.redis_client.pubsub import PubSubChannel
except Exception:  # pragma: no cover - fallback when executed as part of the src package
    from ati_shared_sdk.redis_client.manager import RedisClientManager  # type: ignore
    from ati_shared_sdk.redis_client.pubsub import PubSubChannel  # type: ignore

LOGGER = logging.getLogger(__name__)


class OrdersSnapshotBroadcaster:
    """Coalesce Redis order events into full order list snapshots."""

    def __init__(
        self,
        redis_manager: RedisClientManager,
        hub: WebSocketHub,
        order_client: OrderServiceClient,
        *,
        channels: Sequence[str] = ("orders.status", "orders.fill"),
        debounce_seconds: float = 0.25,
        listen_timeout: float = 0.5,
        min_refresh_interval: float = 1.5,
        default_params: Mapping[str, Any] | None = None,
        pubsub_factory: Callable[[Any], Any] | None = None,
    ) -> None:
        self._redis_manager = redis_manager
        self._hub = hub
        self._order_client = order_client
        self._channels = tuple({channel for channel in channels if channel})
        self._debounce_seconds = max(0.0, debounce_seconds)
        self._listen_timeout = max(0.05, listen_timeout)
        self._min_refresh_interval = max(0.0, min_refresh_interval)
        self._default_params = dict(default_params or {
            "page": 1,
            "page_size": 50,
            "include_deleted": False,
        })
        self._pubsub_factory = pubsub_factory
        self._listener_task: asyncio.Task | None = None
        self._refresh_task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._refresh_trigger = asyncio.Event()
        self._failure_attempts = 0
        self._suppress_until = 0.0
        self._snapshot_lock = asyncio.Lock()
        self._snapshot_cache: Mapping[str, Any] | None = None
        self._snapshot_cached_at = 0.0

    async def start(self) -> None:
        """Start listening to Redis and scheduling snapshot refreshes."""

        if self._listener_task is not None or self._refresh_task is not None:
            return
        self._stop_event.clear()
        self._listener_task = asyncio.create_task(
            self._listen_for_events(), name="orders-snapshot-listener"
        )
        self._refresh_task = asyncio.create_task(
            self._refresh_loop(), name="orders-snapshot-refresher"
        )

    async def stop(self) -> None:
        """Stop the listener and refresher tasks."""

        self._stop_event.set()
        self._refresh_trigger.set()
        tasks = [task for task in (self._listener_task, self._refresh_task) if task]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._listener_task = None
        self._refresh_task = None

    async def _listen_for_events(self) -> None:
        if not self._channels:
            LOGGER.debug("Orders snapshot broadcaster has no Redis channels configured")
            return

        # Use high-level PubSubChannel which implements auto-reconnect and resubscribe
        try:
            pub = PubSubChannel(self._redis_manager)
        except Exception as exc:  # pragma: no cover - redis optional dependency
            LOGGER.error("Unable to initialise Redis pubsub for order snapshots: %s", exc)
            return

        LOGGER.info(
            "Listening for order updates on channels: %s", ", ".join(self._channels)
        )

        listeners: list[Any] = []
        tasks: list[asyncio.Task] = []

        async def _pump(listener: Any, channel_name: str) -> None:
            try:
                async for _ in listener:
                    if self._stop_event.is_set():
                        break
                    self._refresh_trigger.set()
            except asyncio.CancelledError:  # cooperative shutdown
                raise
            except Exception as exc:  # pragma: no cover - defensive logging
                LOGGER.warning(
                    "Error while reading Redis order events on %s: %s", channel_name, exc
                )
            finally:
                with contextlib.suppress(Exception):
                    await listener.aclose()

        try:
            # Create a listener per channel to ensure independent reconnect/resubscribe
            for channel in self._channels:
                try:
                    listener = await pub.listen(channel)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOGGER.warning(
                        "Failed to subscribe to Redis channel %s: %s", channel, exc
                    )
                    await asyncio.sleep(0.5)
                    continue
                listeners.append(listener)
                task = asyncio.create_task(
                    _pump(listener, str(channel)), name=f"orders-events.{channel}"
                )
                tasks.append(task)

            # Wait until stop signal
            await self._stop_event.wait()
        finally:
            # Cancel and cleanup listener tasks
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            for listener in listeners:
                with contextlib.suppress(Exception):
                    await listener.aclose()
            LOGGER.info(
                "Stopped listening for order updates on channels: %s",
                ", ".join(self._channels),
            )

    async def _refresh_loop(self) -> None:
        filters = {
            key: value
            for key, value in self._default_params.items()
            if key not in {"page", "page_size"}
        }
        while not self._stop_event.is_set():
            triggered = await self._wait_for_trigger()
            if not triggered:
                continue
            await self._publish_snapshot(filters)

    async def _wait_for_trigger(self) -> bool:
        try:
            await asyncio.wait_for(self._refresh_trigger.wait(), timeout=1e6)
        except asyncio.TimeoutError:  # pragma: no cover - defensive guard
            return False
        self._refresh_trigger.clear()
        if self._stop_event.is_set():
            return False
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._refresh_trigger.wait(), timeout=self._debounce_seconds
                )
            except asyncio.TimeoutError:
                break
            else:
                self._refresh_trigger.clear()
                continue
        return not self._stop_event.is_set()

    async def _publish_snapshot(self, filters: Mapping[str, Any]) -> None:
        if not self._hub.has_subscribers("orders.snapshot"):
            return
        now = time.monotonic()
        if now < self._suppress_until:
            return
        if self._snapshot_cache is not None:
            refresh_after = self._snapshot_cached_at + self._min_refresh_interval
            remaining = refresh_after - now
            if remaining > 0:
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    pass
                if self._stop_event.is_set():
                    return
                # Events received while waiting are all represented by the
                # authoritative snapshot below. Events arriving during the
                # request remain set and cause one further trailing refresh.
                self._refresh_trigger.clear()
        try:
            payload = await self._get_snapshot_payload(filters)
        except Exception as exc:
            LOGGER.warning("Failed to refresh order snapshot: %s", exc)
            self._failure_attempts = min(self._failure_attempts + 1, 10)
            backoff = min(5.0, 0.5 * (self._failure_attempts ** 2))
            self._suppress_until = time.monotonic() + backoff
            return
        self._failure_attempts = 0
        self._suppress_until = 0.0

        LOGGER.debug(
            "Broadcasting orders snapshot with %d entries", len(payload["orders"]) 
        )
        await self._hub.broadcast("orders.snapshot", payload)

    async def publish_snapshot_to_client(self, client_id: str) -> None:
        """Send the current order snapshot to one WebSocket client on subscribe."""

        filters = {
            key: value
            for key, value in self._default_params.items()
            if key not in {"page", "page_size"}
        }
        try:
            payload = await self._get_snapshot_payload(filters)
        except Exception as exc:
            LOGGER.warning("Failed to send initial order snapshot to %s: %s", client_id, exc)
            return
        await self._hub.send_direct(
            client_id,
            {
                "type": "event",
                "event": "orders.snapshot",
                "payload": payload,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )

    async def _get_snapshot_payload(
        self,
        filters: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        now = time.monotonic()
        if (
            self._snapshot_cache is not None
            and now - self._snapshot_cached_at < self._min_refresh_interval
        ):
            return self._snapshot_cache
        async with self._snapshot_lock:
            now = time.monotonic()
            if (
                self._snapshot_cache is not None
                and now - self._snapshot_cached_at < self._min_refresh_interval
            ):
                return self._snapshot_cache
            params = dict(self._default_params)
            timestamp = datetime.now(timezone.utc).isoformat()
            response = await self._order_client.list_orders(params)
            payload = self._snapshot_payload(response, filters, timestamp)
            self._snapshot_cache = payload
            self._snapshot_cached_at = time.monotonic()
            return payload

    def _snapshot_payload(
        self,
        response: OrderListResponse,
        filters: Mapping[str, Any],
        timestamp: str,
    ) -> Mapping[str, Any]:
        items = [item.model_dump(mode="json") for item in response.items]
        query_metadata = {
            "page": response.page,
            "page_size": response.page_size,
            "filters": dict(filters),
        }
        metadata = {
            "timestamp": timestamp,
            "query": query_metadata,
            "total": response.total,
            "has_next": response.has_next,
        }
        return {
            "orders": items,
            "total": response.total,
            "page": response.page,
            "page_size": response.page_size,
            "has_next": response.has_next,
            "metadata": metadata,
        }


__all__ = ["OrdersSnapshotBroadcaster"]
