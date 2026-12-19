"""Redis-backed order snapshot broadcaster for WebSocket clients."""

from __future__ import annotations

from src.server.order_views import order_list_view

import asyncio
import contextlib
import logging
import json
from datetime import datetime, timezone
import time
from typing import Any, Callable, Literal, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field
from redis.exceptions import (
    AuthenticationError,
    AuthorizationError,
    ConnectionError as RedisConnectionError,
    ResponseError,
    TimeoutError as RedisTimeoutError,
)
from ati_shared_sdk.common.orders import OrderStatus
from src.orders.order_list_contract import OrderListSortDirection, OrderListSortField

from .orders import OrderServiceClient, OrderListResponse
from .websocket import WebSocketHub

try:  # pragma: no cover - optional dependency injection
    from ati_shared_sdk.redis_client.manager import RedisClientManager
    from ati_shared_sdk.redis_client.pubsub import PubSubChannel
except Exception:  # pragma: no cover - fallback when executed as part of the src package
    from ati_shared_sdk.redis_client.manager import RedisClientManager  # type: ignore
    from ati_shared_sdk.redis_client.pubsub import PubSubChannel  # type: ignore

LOGGER = logging.getLogger(__name__)


class OrderStreamQuery(BaseModel):
    model_config = ConfigDict(extra='forbid')
    page: int = Field(1, ge=1)
    page_size: int = Field(50, ge=1, le=500)
    scope: Literal['all', 'active', 'pnl'] = 'all'
    view: Literal['full', 'workspace'] = 'full'
    status: list[OrderStatus] = Field(default_factory=list, max_length=16)
    symbol: str | None = Field(None, max_length=100)
    source: str | None = Field(None, max_length=100)
    strategy: str | None = Field(None, max_length=200)
    deployment_id: int | None = Field(None, ge=1)
    sort_by: OrderListSortField | None = None
    sort_direction: OrderListSortDirection | None = None
    include_deleted: bool = False
    query_id: str = Field('', max_length=4096)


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
        self._default_params["exclude_options"] = True
        self._default_params.setdefault("view", "workspace")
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
        self._client_queries: dict[str, OrderStreamQuery] = {}
        if callable(getattr(hub, 'add_disconnect_listener', None)):
            hub.add_disconnect_listener(self.remove_client_query)

    def set_client_query(self, client_id: str, value: Mapping[str, Any]) -> None:
        self._client_queries[client_id] = OrderStreamQuery.model_validate(value)

    def remove_client_query(self, client_id: str) -> None:
        self._client_queries.pop(client_id, None)

    async def rebind_orders_client(self, client: OrderServiceClient) -> None:
        """Refresh existing subscriptions after a committed service discovery change."""
        async with self._snapshot_lock:
            self._order_client = client
            self._invalidate_and_refresh()

    async def orders_ready(self) -> None:
        """Wake subscribed pages even if the ready endpoint did not change."""
        async with self._snapshot_lock:
            self._invalidate_and_refresh()

    def _invalidate_and_refresh(self) -> None:
        self._snapshot_cache = None
        if self._hub.has_subscribers("orders.snapshot"):
            self._refresh_trigger.set()

    async def start(self) -> None:
        """Start listening to Redis and scheduling snapshot refreshes."""

        if self._listener_task is not None or self._refresh_task is not None:
            return
        if callable(getattr(self._hub, 'add_disconnect_listener', None)):
            self._hub.add_disconnect_listener(self.remove_client_query)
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
        self._client_queries.clear()
        if callable(getattr(self._hub, 'remove_disconnect_listener', None)):
            self._hub.remove_disconnect_listener(self.remove_client_query)

    async def _listen_for_events(self) -> None:
        if not self._channels:
            LOGGER.debug("Orders snapshot broadcaster has no Redis channels configured")
            return

        factory = self._pubsub_factory or PubSubChannel
        try:
            pub = factory(self._redis_manager)
        except Exception as exc:  # pragma: no cover - redis optional dependency
            LOGGER.error("Unable to initialise Redis pubsub for order snapshots: %s", exc)
            return

        LOGGER.info(
            "Listening for order updates on channels: %s", ", ".join(self._channels)
        )

        async def _pump(channel: str) -> None:
            retry_delay = 0.0
            awaiting_write_recovery = False
            while not self._stop_event.is_set():
                listener = None
                reason = "subscription ended"
                try:
                    if awaiting_write_recovery:
                        # An existing Pub/Sub pool can subscribe while Redis still rejects PING.
                        client = await self._redis_manager.get_client()
                        await client.ping()
                    listener = await pub.listen(channel)
                    awaiting_write_recovery = False
                    if retry_delay:
                        # Re-read the canonical snapshot after the delivery gap.
                        self._refresh_trigger.set()
                    async for _ in listener:
                        self._refresh_trigger.set()
                        retry_delay = 0.0
                except Exception as exc:
                    message = str(exc)
                    rdb_write_blocked = (
                        isinstance(exc, ResponseError)
                        and message.startswith("MISCONF ")
                        and "stop-writes-on-bgsave-error" in message
                    )
                    transport_interrupted = (
                        isinstance(exc, (RedisConnectionError, RedisTimeoutError, ConnectionError, TimeoutError))
                        and not isinstance(exc, (AuthenticationError, AuthorizationError))
                    )
                    if not (rdb_write_blocked or transport_interrupted):
                        LOGGER.warning("Redis order event stream failed on %s: %s", channel, exc)
                        return
                    awaiting_write_recovery |= rdb_write_blocked
                    reason = "writes unavailable" if rdb_write_blocked else type(exc).__name__
                finally:
                    if listener is not None:
                        with contextlib.suppress(Exception):
                            await listener.aclose()
                retry_delay = min(max(1.0, retry_delay * 2), 15.0)
                LOGGER.warning("Redis order event stream on %s interrupted (%s); reconnecting in %ss",
                               channel, reason, retry_delay)
                await asyncio.sleep(retry_delay)

        tasks = [
            asyncio.create_task(_pump(channel), name=f"orders-events.{channel}")
            for channel in self._channels
        ]
        try:
            await self._stop_event.wait()
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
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
        await self._refresh_trigger.wait()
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
        refresh_after = self._suppress_until
        if self._snapshot_cache is not None:
            refresh_after = max(refresh_after, self._snapshot_cached_at + self._min_refresh_interval)
        if refresh_after > now:
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=refresh_after - now)
            except asyncio.TimeoutError:
                pass
            if self._stop_event.is_set() or not self._hub.has_subscribers("orders.snapshot"):
                return
            # Coalesce hints already represented by this read. Hints arriving
            # during the request remain set for a trailing refresh.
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
        # A selected page is a server-side query, including membership and
        # totals. Push it directly; the browser never follows a push with GET.
        snapshots: dict[tuple[int, str], Mapping[str, Any]] = {}
        for client_id, query in tuple(self._client_queries.items()):
            try:
                await self._publish_client_query(client_id, query, snapshots)
            except Exception:
                LOGGER.warning('Failed to push selected orders page to %s', client_id, exc_info=True)

    async def _publish_client_query(self, client_id, query, snapshots=None):
        order_client = self._order_client
        params = query.model_dump(mode='json', exclude={'query_id'}, exclude_none=True)
        params['exclude_options'] = True
        key = (id(order_client), json.dumps(params, sort_keys=True))
        snapshots = snapshots if snapshots is not None else {}
        if key not in snapshots:
            timestamp = datetime.now(timezone.utc).isoformat()
            response = await order_client.list_orders(params)
            filters = {k: v for k, v in params.items() if k not in {'page', 'page_size'}}
            snapshots[key] = self._snapshot_payload(response, filters, timestamp)
        if self._order_client is not order_client or self._client_queries.get(client_id) is not query:
            return
        snapshot = snapshots[key]
        payload = {**snapshot, 'metadata': {**snapshot['metadata'], 'client_query': query.query_id}}
        await self._hub.send_direct(client_id, {'type': 'event', 'event': 'orders.snapshot',
            'payload': payload, 'timestamp': datetime.now(timezone.utc).isoformat()})

    async def publish_snapshot_to_client(self, client_id: str) -> None:
        """Send the current order snapshot to one WebSocket client on subscribe."""

        if client_id in self._client_queries:
            await self._publish_client_query(client_id, self._client_queries[client_id])
            return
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
        items = [order_list_view(item.model_dump(mode="json", exclude_none=True)) for item in response.items]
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
            **({"subtotal": response.subtotal.model_dump()} if getattr(response, "subtotal", None) is not None else {}),
            "metadata": metadata,
        }


__all__ = ["OrdersSnapshotBroadcaster"]
