from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from src.backtest_service.scheduler import EventScheduler, ScheduledEvent


class RecordingChannel:
    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, object]]] = []
        self.queue: asyncio.Queue[tuple[str, dict[str, object]]] = asyncio.Queue()

    async def publish(self, channel: str, message: dict[str, object]) -> int:
        self.messages.append((channel, message))
        await self.queue.put((channel, message))
        return 1


class RecordingWebSocket:
    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []

    async def send(self, message: dict[str, object]) -> None:
        self.messages.append(message)


@pytest.mark.anyio
async def test_scheduler_replays_events_in_order() -> None:
    channel = RecordingChannel()
    websocket = RecordingWebSocket()
    scheduler = EventScheduler(
        redis_channel=channel,
        websocket_broadcast=websocket.send,
        loop_tick_ms=5,
        speed=50.0,
    )

    start = datetime(2024, 1, 1, 9, 30, tzinfo=timezone.utc)
    events = [
        ScheduledEvent(timestamp=start, channel="backtest:bar", payload={"sequence": 1}),
        ScheduledEvent(
            timestamp=start + timedelta(seconds=1),
            channel="backtest:bar",
            payload={"sequence": 2},
        ),
        ScheduledEvent(
            timestamp=start + timedelta(seconds=2),
            channel="backtest:bar",
            payload={"sequence": 3},
        ),
    ]

    await scheduler.schedule(events)
    await scheduler.start()
    await scheduler.wait_until_complete()

    assert [payload["sequence"] for _, payload in channel.messages] == [1, 2, 3]
    assert [message["sequence"] for message in websocket.messages] == [1, 2, 3]
    assert all("channel" in message and "event_type" in message for message in websocket.messages)
    assert all(isinstance(message["timestamp"], str) for message in websocket.messages)


@pytest.mark.anyio
async def test_scheduler_pause_and_resume() -> None:
    channel = RecordingChannel()
    scheduler = EventScheduler(redis_channel=channel, loop_tick_ms=5, speed=20.0)

    start = datetime(2024, 1, 1, 9, 30, tzinfo=timezone.utc)
    events = [
        ScheduledEvent(timestamp=start, channel="backtest:bar", payload={"sequence": 1}),
        ScheduledEvent(
            timestamp=start + timedelta(seconds=1),
            channel="backtest:bar",
            payload={"sequence": 2},
        ),
    ]

    await scheduler.schedule(events)
    await scheduler.start()

    first_channel, first_payload = await asyncio.wait_for(channel.queue.get(), timeout=1)
    assert first_payload["sequence"] == 1
    assert first_channel == "backtest:bar"

    paused = await scheduler.pause()
    assert paused is True

    await asyncio.sleep(0.05)
    assert channel.queue.empty()

    resumed = await scheduler.resume()
    assert resumed is True

    second_channel, second_payload = await asyncio.wait_for(channel.queue.get(), timeout=1)
    assert second_payload["sequence"] == 2
    assert second_channel == "backtest:bar"

    await scheduler.wait_until_complete()
