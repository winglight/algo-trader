from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.broker.client import BrokerRunnerClient


class _QueueListener:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[object] = asyncio.Queue()

    def __aiter__(self) -> _QueueListener:
        return self

    async def __anext__(self) -> object:
        return await self.queue.get()

    async def aclose(self) -> None:
        return None


class _FakePubSub:
    def __init__(self) -> None:
        self.listeners: dict[str, _QueueListener] = {}
        self.ready = asyncio.Event()

    async def listen(self, channel: str) -> _QueueListener:
        listener = _QueueListener()
        self.listeners[channel] = listener
        if channel == "broker_runner.connection_state":
            self.ready.set()
        return listener


@pytest.mark.asyncio
async def test_resubscription_registration_starts_connection_state_listener() -> None:
    channels = {
        "trade_updates": "broker_runner.trade_updates",
        "account_summaries": "broker_runner.account_summaries",
        "position_snapshots": "broker_runner.position_snapshots",
        "connection_state": "broker_runner.connection_state",
    }
    client = BrokerRunnerClient(
        SimpleNamespace(),
        explicit_channels=channels,
    )
    pubsub = _FakePubSub()
    client._pubsub = pubsub  # noqa: SLF001
    resubscribe = AsyncMock()

    client.add_resub_task(resubscribe)
    await asyncio.wait_for(pubsub.ready.wait(), timeout=1.0)
    await pubsub.listeners[channels["connection_state"]].queue.put(
        {"state": "restored", "payload": {"reconnect_reason": "ib_error_1102"}}
    )
    for _ in range(10):
        if resubscribe.await_count:
            break
        await asyncio.sleep(0)

    resubscribe.assert_awaited_once_with()
    await client.close()


@pytest.mark.asyncio
async def test_completed_event_listener_is_recreated() -> None:
    client = BrokerRunnerClient(
        SimpleNamespace(),
        explicit_channels={
            "trade_updates": "broker_runner.trade_updates",
            "account_summaries": "broker_runner.account_summaries",
            "position_snapshots": "broker_runner.position_snapshots",
            "connection_state": "broker_runner.connection_state",
        },
    )
    pubsub = _FakePubSub()
    client._pubsub = pubsub  # noqa: SLF001
    client._ensure_event_tasks()  # noqa: SLF001
    original = {
        task.get_name(): task
        for task in client._event_tasks  # noqa: SLF001
    }
    position_task = original["broker-runner-position-snapshots"]
    position_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await position_task

    client._ensure_event_tasks()  # noqa: SLF001
    replacement = {
        task.get_name(): task
        for task in client._event_tasks  # noqa: SLF001
    }

    assert replacement["broker-runner-position-snapshots"] is not position_task
    assert replacement["broker-runner-trade-updates"] is original["broker-runner-trade-updates"]
    await client.close()
