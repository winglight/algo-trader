import asyncio
from collections.abc import Mapping

import anyio
import pytest

from server.orders import OrderListResponse, OrderRecordPayload
from server.orders_stream import OrdersSnapshotBroadcaster


class _StubPubSub:
    def __init__(self) -> None:
        self.channels: list[str] = []
        self._queue: asyncio.Queue[Mapping[str, object]] = asyncio.Queue()
        self.closed = False

    async def psubscribe(self, *channels: str) -> None:
        self.channels.extend(channels)

    async def get_message(self, *, ignore_subscribe_messages: bool = True, timeout: float) -> Mapping[str, object] | None:
        try:
            return await asyncio.wait_for(self._queue.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return None

    async def punsubscribe(self, *channels: str) -> None:  # pragma: no cover - noop
        return

    async def close(self) -> None:  # pragma: no cover - noop
        self.closed = True

    def push(self, message: Mapping[str, object]) -> None:
        self._queue.put_nowait(message)


class _StubRedisClient:
    def __init__(self, pubsub: _StubPubSub) -> None:
        self._pubsub = pubsub

    def pubsub(self) -> _StubPubSub:
        return self._pubsub


class _StubRedisManager:
    def __init__(self, pubsub: _StubPubSub) -> None:
        self._pubsub = pubsub

    async def get_client(self) -> _StubRedisClient:
        return _StubRedisClient(self._pubsub)


class _StubHub:
    def __init__(self) -> None:
        self.events: list[tuple[str, Mapping[str, object], bool]] = []

    async def broadcast(self, event_type: str, payload: Mapping[str, object], *, include_metadata: bool = False) -> None:
        self.events.append((event_type, payload, include_metadata))


class _StubOrderClient:
    def __init__(self) -> None:
        self.calls = 0
        self.params: list[dict[str, object]] = []
        self.status = "PENDING"

    async def list_orders(self, params: Mapping[str, object]) -> OrderListResponse:
        self.calls += 1
        self.params.append(dict(params))
        record = OrderRecordPayload(
            id=1,
            symbol="AAPL",
            status=self.status,
            side="BUY",
            quantity=1,
            filled_quantity=1 if self.status == "FILLED" else 0,
        )
        return OrderListResponse(
            items=[record],
            total=1,
            page=int(params.get("page", 1)),
            page_size=int(params.get("page_size", 50)),
            has_next=False,
        )


async def _wait_for_events(hub: _StubHub, count: int, timeout: float = 1.0) -> None:
    deadline = anyio.current_time() + timeout
    while len(hub.events) < count:
        if anyio.current_time() >= deadline:
            raise AssertionError(f"Timed out waiting for {count} events")
        await anyio.sleep(0.01)


@pytest.fixture
def ensure_asyncio_backend(anyio_backend: str) -> None:
    assert anyio_backend == "asyncio"


@pytest.mark.anyio("asyncio")
async def test_orders_snapshot_broadcaster_emits_snapshots(ensure_asyncio_backend: None) -> None:
    pubsub = _StubPubSub()
    manager = _StubRedisManager(pubsub)
    hub = _StubHub()
    order_client = _StubOrderClient()

    broadcaster = OrdersSnapshotBroadcaster(
        manager,
        hub,
        order_client,
        channels=("orders.status",),
        debounce_seconds=0.05,
        listen_timeout=0.05,
        pubsub_factory=lambda _: pubsub,
    )

    await broadcaster.start()
    try:
        await _wait_for_events(hub, 1)
        assert order_client.calls >= 1
        first_event_type, first_payload, _ = hub.events[0]
        assert first_event_type == "orders.snapshot"
        assert first_payload["metadata"]["query"]["page"] == 1
        assert first_payload["metadata"]["query"]["page_size"] == 50
        assert first_payload["metadata"]["query"]["filters"]["include_deleted"] is False
        assert first_payload["orders"][0]["status"] == "PENDING"

        order_client.status = "FILLED"
        pubsub.push({"channel": "orders.status", "data": {"id": 1}})
        await _wait_for_events(hub, 2)
        _, second_payload, _ = hub.events[-1]
        assert second_payload["orders"][0]["status"] == "FILLED"
        assert order_client.calls >= 2
    finally:
        await broadcaster.stop()
