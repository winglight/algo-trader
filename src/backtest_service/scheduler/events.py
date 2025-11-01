"""Event scheduling helpers used to replay historical data."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import monotonic
from typing import Awaitable, Callable, Iterable, Mapping

from src.redis_client.pubsub import PubSubChannel

LOGGER = logging.getLogger(__name__)

__all__ = ["EventScheduler", "ScheduledEvent"]

BroadcastFunc = Callable[[Mapping[str, object]], Awaitable[None]]


@dataclass(slots=True)
class ScheduledEvent:
    """Represents an event scheduled for playback."""

    timestamp: datetime
    channel: str
    payload: Mapping[str, object]
    event_type: str = field(default="bar")


class EventScheduler:
    """Schedule and replay timeline events to Redis and WebSocket sinks."""

    def __init__(
        self,
        *,
        redis_channel: PubSubChannel | None = None,
        websocket_broadcast: BroadcastFunc | None = None,
        loop_tick_ms: int = 50,
        speed: float = 1.0,
    ) -> None:
        if loop_tick_ms <= 0:
            raise ValueError("loop_tick_ms must be positive")
        if speed <= 0:
            raise ValueError("speed must be positive")

        self._redis_channel = redis_channel
        self._websocket_broadcast = websocket_broadcast
        self._tick_interval = max(loop_tick_ms, 1) / 1000.0
        self._speed = float(speed)
        self._events: list[ScheduledEvent] = []
        self._queue_lock = asyncio.Lock()
        self._state_lock = asyncio.Lock()
        self._resume_event = asyncio.Event()
        self._resume_event.set()
        self._completed = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._stop_requested = False

    @property
    def speed(self) -> float:
        """Return the current playback speed multiplier."""

        return self._speed

    def update_speed(self, multiplier: float) -> None:
        """Update the playback speed multiplier."""

        if multiplier <= 0:
            raise ValueError("multiplier must be positive")
        self._speed = float(multiplier)

    async def schedule(self, events: Iterable[ScheduledEvent]) -> None:
        """Enqueue events for playback."""

        async with self._queue_lock:
            for event in events:
                self._events.append(event)
            self._events.sort(key=lambda item: item.timestamp)
            if self._events:
                self._completed.clear()

    async def start(self) -> None:
        """Start the scheduler loop."""

        async with self._state_lock:
            if self._task is not None and not self._task.done():
                raise RuntimeError("EventScheduler is already running")
            self._stop_requested = False
            self._resume_event.set()
            self._completed.clear()
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """Stop the scheduler and wait for the loop to terminate."""

        async with self._state_lock:
            task = self._task
            if task is None:
                return
            self._stop_requested = True
            self._resume_event.set()
        try:
            await task
        finally:
            self._task = None

    async def pause(self) -> bool:
        """Pause playback; returns ``True`` when the state changes."""

        async with self._state_lock:
            if self._task is None or self._task.done():
                return False
            if not self._resume_event.is_set():
                return False
            self._resume_event.clear()
            return True

    async def resume(self) -> bool:
        """Resume playback; returns ``True`` when the state changes."""

        async with self._state_lock:
            if self._task is None or self._task.done():
                return False
            if self._resume_event.is_set():
                return False
            self._resume_event.set()
            return True

    async def wait_until_complete(self) -> None:
        """Block until all scheduled events have been processed."""

        task = self._task
        if task is None:
            return
        await self._completed.wait()
        try:
            await task
        finally:
            self._task = None

    async def broadcast(self, event: ScheduledEvent) -> None:
        """Publish ``event`` to Redis and the optional WebSocket callback."""

        message = self._prepare_payload(event)

        if self._redis_channel is not None:
            try:
                await self._redis_channel.publish(event.channel, message)
            except Exception:  # noqa: BLE001 - logging and continue
                LOGGER.exception("Failed to publish event to Redis channel %s", event.channel)

        if self._websocket_broadcast is not None:
            try:
                await self._websocket_broadcast(dict(message))
            except Exception:  # noqa: BLE001 - logging and continue
                LOGGER.exception(
                    "Failed to broadcast event to websocket subscribers on %s",
                    event.channel,
                )

    async def _run(self) -> None:
        previous_ts: datetime | None = None
        try:
            while True:
                async with self._queue_lock:
                    if not self._events:
                        break
                    event = self._events.pop(0)
                if self._stop_requested:
                    break

                delay = 0.0
                if previous_ts is not None:
                    delta_seconds = (event.timestamp - previous_ts).total_seconds()
                    if delta_seconds > 0:
                        delay = delta_seconds / self._speed
                previous_ts = event.timestamp

                if delay > 0:
                    await self._wait(delay)
                    if self._stop_requested:
                        break

                await self.broadcast(event)
        finally:
            self._completed.set()

    async def _wait(self, duration: float) -> None:
        target = monotonic() + duration
        while not self._stop_requested:
            await self._resume_event.wait()
            remaining = target - monotonic()
            if remaining <= 0:
                break
            sleep_time = min(self._tick_interval, remaining)
            await asyncio.sleep(sleep_time)

    def _prepare_payload(self, event: ScheduledEvent) -> dict[str, object]:
        payload = dict(event.payload)
        timestamp_value = payload.get("timestamp", event.timestamp)
        payload["timestamp"] = self._serialise_timestamp(timestamp_value, event.timestamp)
        payload.setdefault("event_type", event.event_type)
        payload.setdefault("channel", event.channel)
        return payload

    def _serialise_timestamp(
        self,
        value: object,
        default: datetime,
    ) -> str:
        if isinstance(value, datetime):
            return value.astimezone(timezone.utc).isoformat()
        if isinstance(value, str):
            return value
        return default.astimezone(timezone.utc).isoformat()
