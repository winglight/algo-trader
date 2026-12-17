from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError, ResponseError

from src.server.orders_stream import OrdersSnapshotBroadcaster


class _Hub:
    def __init__(self) -> None:
        self.broadcasts: list[tuple[str, Any]] = []

    def has_subscribers(self, _topic: str) -> bool:
        return True

    async def broadcast(self, topic: str, payload: Any) -> None:
        self.broadcasts.append((topic, payload))


def test_snapshot_refresh_inside_minimum_interval_is_delayed_not_dropped() -> None:
    async def _run() -> None:
        hub = _Hub()
        broadcaster = OrdersSnapshotBroadcaster(
            redis_manager=object(),  # type: ignore[arg-type]
            hub=hub,  # type: ignore[arg-type]
            order_client=object(),  # type: ignore[arg-type]
            min_refresh_interval=0.05,
        )
        broadcaster._snapshot_cache = {"orders": [{"id": "old"}]}
        broadcaster._snapshot_cached_at = time.monotonic()
        refresh_calls: list[float] = []

        async def _fresh_snapshot(_filters: dict[str, Any]) -> dict[str, Any]:
            refresh_calls.append(time.monotonic())
            return {"orders": [{"id": "new", "commission": 1.25, "pnl": 4.5}]}

        broadcaster._get_snapshot_payload = _fresh_snapshot  # type: ignore[method-assign]
        started_at = time.monotonic()

        await broadcaster._publish_snapshot({})

        assert len(refresh_calls) == 1
        assert refresh_calls[0] - started_at >= 0.04
        assert hub.broadcasts == [
            (
                "orders.snapshot",
                {"orders": [{"id": "new", "commission": 1.25, "pnl": 4.5}]},
            )
        ]

    asyncio.run(_run())


class _RedisListener:
    def __init__(self) -> None:
        self.received: asyncio.Queue[Any] = asyncio.Queue()
        self.close_count = 0

    def __aiter__(self):
        return self

    async def __anext__(self):
        value = await self.received.get()
        if isinstance(value, Exception):
            raise value
        return value

    async def aclose(self) -> None:
        self.close_count += 1


@pytest.mark.parametrize("failure_phase, failure_kind", [
    ("subscribe", "rdb"), ("listen", "rdb"),
    ("subscribe", "connection"), ("listen", "connection"), ("listen", "eof"),
])
def test_orders_snapshot_resumes_after_redis_recovers(failure_phase, failure_kind, monkeypatch):
    async def run():
        unavailable = {
            "rdb": ResponseError("MISCONF Redis is configured to save RDB snapshots "
                                 "(stop-writes-on-bgsave-error option)"),
            "connection": RedisConnectionError("Redis restarted"),
            "eof": StopAsyncIteration(),
        }[failure_kind]
        failed = _RedisListener()
        recovered = _RedisListener()
        fills = _RedisListener()
        failed.received.put_nowait(unavailable)
        first_status_subscription = asyncio.Event()
        recovery_probe_started = asyncio.Event()
        allow_recovery = asyncio.Event()
        refreshes: asyncio.Queue[None] = asyncio.Queue()
        status_attempts = 0
        probe_attempts = 0

        async def listen(channel):
            nonlocal status_attempts
            if channel == "orders.fill":
                return fills
            status_attempts += 1
            if status_attempts == 1:
                first_status_subscription.set()
                if failure_phase == "subscribe":
                    raise unavailable
                return failed
            if failure_kind != "rdb":
                recovery_probe_started.set()
                await allow_recovery.wait()
            return recovered

        async def load_snapshot(_filters):
            refreshes.put_nowait(None)
            return {"orders": []}

        async def ping():
            nonlocal probe_attempts
            probe_attempts += 1
            recovery_probe_started.set()
            if failure_phase == "listen" and probe_attempts == 1:
                raise RedisConnectionError("Redis restarted during recovery")
            await allow_recovery.wait()

        async def get_redis_client():
            return SimpleNamespace(ping=ping)

        broadcaster = OrdersSnapshotBroadcaster(
            SimpleNamespace(get_client=get_redis_client), _Hub(), object(),
            debounce_seconds=0,
            min_refresh_interval=0,
            pubsub_factory=lambda _: SimpleNamespace(listen=listen),
        )
        monkeypatch.setattr(broadcaster, "_get_snapshot_payload", load_snapshot)
        await broadcaster.start()
        try:
            await asyncio.wait_for(first_status_subscription.wait(), timeout=3)
            fills.received.put_nowait({"event": "orders.fill"})
            await asyncio.wait_for(refreshes.get(), timeout=3)
            assert status_attempts == 1

            await asyncio.wait_for(recovery_probe_started.wait(), timeout=3)
            assert status_attempts == (1 if failure_kind == "rdb" else 2)
            allow_recovery.set()
            await asyncio.wait_for(refreshes.get(), timeout=5)
            assert status_attempts == 2
            assert probe_attempts == ((2 if failure_phase == "listen" else 1) if failure_kind == "rdb" else 0)
            assert failed.close_count == (1 if failure_phase == "listen" else 0)

            recovered.received.put_nowait({"event": "orders.status"})
            await asyncio.wait_for(refreshes.get(), timeout=3)
        finally:
            await broadcaster.stop()

        assert recovered.close_count == fills.close_count == 1
        assert status_attempts == 2

    asyncio.run(run())
