"""Bounded single-flight queries and reference-counted runtime streams."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Hashable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Generic, TypeVar
from uuid import uuid4


T = TypeVar("T")
K = TypeVar("K", bound=Hashable)


class AsyncSingleFlightCache(Generic[K, T]):
    """Shares concurrent work and bounds unique in-flight broker requests."""

    def __init__(self, *, max_concurrency: int, ttl_seconds: float | None = None) -> None:
        if max_concurrency < 1:
            raise ValueError("screener_runtime_concurrency_invalid")
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._tasks: dict[K, asyncio.Task[T]] = {}
        self._results: dict[K, T] = {}
        self._result_times: dict[K, float] = {}
        self._ttl_seconds = ttl_seconds
        self._lock = asyncio.Lock()

    async def get(self, key: K, loader: Callable[[], Awaitable[T]]) -> T:
        async with self._lock:
            if key in self._results:
                stored_at = self._result_times.get(key, 0.0)
                if self._ttl_seconds is None or time.monotonic() - stored_at < self._ttl_seconds:
                    return self._results[key]
                self._results.pop(key, None)
                self._result_times.pop(key, None)
            task = self._tasks.get(key)
            if task is None:
                task = asyncio.create_task(
                    self._load(key, loader), name=f"screener-single-flight:{key}"
                )
                self._tasks[key] = task
        return await asyncio.shield(task)

    async def _load(self, key: K, loader: Callable[[], Awaitable[T]]) -> T:
        try:
            async with self._semaphore:
                result = await loader()
            async with self._lock:
                self._results[key] = result
                self._result_times[key] = time.monotonic()
            return result
        finally:
            async with self._lock:
                self._tasks.pop(key, None)

    async def invalidate(self, key: K | None = None) -> None:
        async with self._lock:
            if key is None:
                self._results.clear()
                self._result_times.clear()
            else:
                self._results.pop(key, None)
                self._result_times.pop(key, None)

    async def close(self) -> None:
        async with self._lock:
            tasks = tuple(self._tasks.values())
            self._tasks.clear()
            self._results.clear()
            self._result_times.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task


@dataclass(slots=True)
class _StreamEntry(Generic[T]):
    stream: AsyncIterator[T]
    pump: asyncio.Task[None] | None = None
    subscribers: dict[str, asyncio.Queue[T | BaseException | object]] = field(
        default_factory=dict
    )
    detach_task: asyncio.Task[None] | None = None


_CLOSED = object()


class StreamSubscription(Generic[T]):
    def __init__(
        self,
        *,
        pool: "ReferenceCountedStreamPool[Hashable, T]",
        key: Hashable,
        subscriber_id: str,
        queue: asyncio.Queue[T | BaseException | object],
    ) -> None:
        self._pool = pool
        self._key = key
        self._subscriber_id = subscriber_id
        self._queue = queue
        self._closed = False

    def __aiter__(self) -> "StreamSubscription[T]":
        return self

    async def __anext__(self) -> T:
        item = await self._queue.get()
        if item is _CLOSED:
            raise StopAsyncIteration
        if isinstance(item, BaseException):
            raise item
        return item

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._pool.unsubscribe(self._key, self._subscriber_id)


class ReferenceCountedStreamPool(Generic[K, T]):
    """One broker stream per key with latest-only fanout and delayed detach."""

    def __init__(
        self,
        *,
        factory: Callable[[K], Awaitable[AsyncIterator[T]]],
        detach_delay_seconds: float = 2.0,
    ) -> None:
        if detach_delay_seconds < 0:
            raise ValueError("screener_runtime_detach_delay_invalid")
        self._factory = factory
        self._detach_delay = detach_delay_seconds
        self._entries: dict[K, _StreamEntry[T]] = {}
        self._lock = asyncio.Lock()
        self._closed = False

    async def subscribe(self, key: K) -> StreamSubscription[T]:
        async with self._lock:
            if self._closed:
                raise RuntimeError("screener_runtime_stream_pool_closed")
            entry = self._entries.get(key)
            if entry is None:
                stream = await self._factory(key)
                entry = _StreamEntry(stream=stream)
                self._entries[key] = entry
                entry.pump = asyncio.create_task(
                    self._pump(key, entry), name=f"screener-stream-pump:{key}"
                )
            if entry.detach_task is not None:
                entry.detach_task.cancel()
                entry.detach_task = None
            subscriber_id = uuid4().hex
            queue: asyncio.Queue[T | BaseException | object] = asyncio.Queue(maxsize=1)
            entry.subscribers[subscriber_id] = queue
            return StreamSubscription(
                pool=self,  # type: ignore[arg-type]
                key=key,
                subscriber_id=subscriber_id,
                queue=queue,
            )

    async def unsubscribe(self, key: K, subscriber_id: str) -> None:
        async with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return
            entry.subscribers.pop(subscriber_id, None)
            if entry.subscribers or entry.detach_task is not None:
                return
            entry.detach_task = asyncio.create_task(
                self._delayed_detach(key, entry),
                name=f"screener-stream-detach:{key}",
            )

    async def _pump(self, key: K, entry: _StreamEntry[T]) -> None:
        terminal: BaseException | object = _CLOSED
        try:
            async for item in entry.stream:
                async with self._lock:
                    queues = tuple(entry.subscribers.values())
                for queue in queues:
                    _latest_only_put(queue, item)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # fan out the stable stream error
            terminal = exc
        finally:
            async with self._lock:
                current = self._entries.get(key)
                queues = (
                    tuple(current.subscribers.values()) if current is entry else ()
                )
                # A completed pump cannot serve a later subscriber. Remove it
                # before notifying current subscribers so an immediate retry
                # creates a fresh upstream stream instead of attaching to a
                # dead entry and waiting forever.
                if current is entry:
                    self._entries.pop(key, None)
            for queue in queues:
                _latest_only_put(queue, terminal)

    async def _delayed_detach(self, key: K, entry: _StreamEntry[T]) -> None:
        try:
            if self._detach_delay:
                await asyncio.sleep(self._detach_delay)
            async with self._lock:
                current = self._entries.get(key)
                if current is not entry or entry.subscribers:
                    return
                self._entries.pop(key, None)
                entry.detach_task = None
            await _close_stream_entry(entry)
        except asyncio.CancelledError:
            raise

    async def subscriber_count(self, key: K) -> int:
        async with self._lock:
            entry = self._entries.get(key)
            return len(entry.subscribers) if entry is not None else 0

    async def active_stream_count(self) -> int:
        async with self._lock:
            return len(self._entries)

    async def close(self) -> None:
        async with self._lock:
            if self._closed:
                return
            self._closed = True
            entries = tuple(self._entries.values())
            self._entries.clear()
        for entry in entries:
            await _close_stream_entry(entry)


def _latest_only_put(
    queue: asyncio.Queue[T | BaseException | object], item: T | BaseException | object
) -> None:
    if queue.full():
        with suppress(asyncio.QueueEmpty):
            queue.get_nowait()
    queue.put_nowait(item)


async def _close_stream_entry(entry: _StreamEntry[T]) -> None:
    detach = entry.detach_task
    entry.detach_task = None
    if detach is not None and detach is not asyncio.current_task():
        detach.cancel()
        with suppress(asyncio.CancelledError):
            await detach
    pump = entry.pump
    entry.pump = None
    if pump is not None:
        pump.cancel()
        with suppress(asyncio.CancelledError):
            await pump
    close = getattr(entry.stream, "aclose", None)
    if close is not None:
        with suppress(Exception):
            await close()
    for queue in entry.subscribers.values():
        _latest_only_put(queue, _CLOSED)
    entry.subscribers.clear()


__all__ = [
    "AsyncSingleFlightCache",
    "ReferenceCountedStreamPool",
    "StreamSubscription",
]
