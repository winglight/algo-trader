from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from src.screeners.runtime_resources import (
    AsyncSingleFlightCache,
    ReferenceCountedStreamPool,
)


class ControlledStream:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[int | None] = asyncio.Queue()
        self.closed = 0

    def __aiter__(self) -> "ControlledStream":
        return self

    async def __anext__(self) -> int:
        value = await self.queue.get()
        if value is None:
            raise StopAsyncIteration
        return value

    async def aclose(self) -> None:
        self.closed += 1
        await self.queue.put(None)


@pytest.mark.asyncio
async def test_single_flight_shares_work_and_caches_session_result() -> None:
    cache: AsyncSingleFlightCache[str, list[int]] = AsyncSingleFlightCache(
        max_concurrency=1
    )
    calls = 0
    release = asyncio.Event()

    async def load() -> list[int]:
        nonlocal calls
        calls += 1
        await release.wait()
        return [1, 2, 3]

    first = asyncio.create_task(cache.get("AAPL:history", load))
    second = asyncio.create_task(cache.get("AAPL:history", load))
    await asyncio.sleep(0.01)
    assert calls == 1
    release.set()
    assert await first == [1, 2, 3]
    assert await second == [1, 2, 3]
    assert await cache.get("AAPL:history", load) == [1, 2, 3]
    assert calls == 1
    await cache.close()


@pytest.mark.asyncio
async def test_stream_pool_reuses_stream_and_delays_exactly_once_detach() -> None:
    streams: list[ControlledStream] = []

    async def factory(_key: str) -> AsyncIterator[int]:
        stream = ControlledStream()
        streams.append(stream)
        return stream

    pool: ReferenceCountedStreamPool[str, int] = ReferenceCountedStreamPool(
        factory=factory,
        detach_delay_seconds=0.03,
    )
    first = await pool.subscribe("conid:1")
    second = await pool.subscribe("conid:1")
    assert len(streams) == 1
    assert await pool.subscriber_count("conid:1") == 2

    await streams[0].queue.put(10)
    assert await asyncio.wait_for(anext(first), timeout=1) == 10
    assert await asyncio.wait_for(anext(second), timeout=1) == 10

    await first.aclose()
    assert streams[0].closed == 0
    await second.aclose()
    await asyncio.sleep(0.01)
    reentered = await pool.subscribe("conid:1")
    await asyncio.sleep(0.04)
    assert len(streams) == 1
    assert streams[0].closed == 0

    await reentered.aclose()
    await asyncio.sleep(0.05)
    assert streams[0].closed == 1
    assert await pool.active_stream_count() == 0
    await pool.close()


@pytest.mark.asyncio
async def test_stream_pool_uses_latest_only_backpressure() -> None:
    stream = ControlledStream()

    async def factory(_key: str) -> AsyncIterator[int]:
        return stream

    pool: ReferenceCountedStreamPool[str, int] = ReferenceCountedStreamPool(
        factory=factory,
        detach_delay_seconds=0,
    )
    subscription = await pool.subscribe("conid:1")
    await stream.queue.put(1)
    await stream.queue.put(2)
    await stream.queue.put(3)
    await asyncio.sleep(0)
    assert await asyncio.wait_for(anext(subscription), timeout=1) == 3
    await subscription.aclose()
    await asyncio.sleep(0)
    await pool.close()


@pytest.mark.asyncio
async def test_stream_pool_recreates_upstream_after_terminal_end() -> None:
    calls = 0

    async def factory(_key: str) -> AsyncIterator[int]:
        nonlocal calls
        calls += 1

        async def ended():
            if False:
                yield 0

        return ended()

    pool: ReferenceCountedStreamPool[str, int] = ReferenceCountedStreamPool(
        factory=factory,
        detach_delay_seconds=0,
    )
    first = await pool.subscribe("conid:1")
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(first), timeout=1)
    second = await pool.subscribe("conid:1")
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(second), timeout=1)

    assert calls == 2
    await first.aclose()
    await second.aclose()
    await pool.close()
