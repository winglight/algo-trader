import asyncio
from typing import Any, AsyncIterator

import pytest

from src.broker_runner.stream_manager import BrokerStreamManager


class _Publisher:
    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        self.messages.append((channel, payload))


async def _failing_iterator() -> AsyncIterator[dict[str, Any]]:
    raise RuntimeError("transient stream failure")
    yield {}


async def _single_item_iterator(value: int) -> AsyncIterator[dict[str, Any]]:
    yield {"value": value}


@pytest.mark.asyncio
async def test_stream_manager_retries_with_same_stream_channel() -> None:
    publisher = _Publisher()
    manager = BrokerStreamManager(
        adapter_id="test",
        channel_prefix="broker_runner",
        publisher=publisher,  # type: ignore[arg-type]
        execution_target_id="execution-target-1",
        market_data_target_id="market-data-target-1",
    )
    attempts = 0

    async def retry_factory() -> AsyncIterator[dict[str, Any]]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return _failing_iterator()
        return _single_item_iterator(attempts)

    initial = await retry_factory()
    handle = await manager.start_stream(
        "historical_bars",
        initial,
        retry_factory=retry_factory,
        retry_initial_delay=0.01,
        retry_max_delay=0.01,
    )

    for _ in range(20):
        if publisher.messages:
            break
        await asyncio.sleep(0.01)

    assert attempts == 2
    assert publisher.messages
    channel, envelope = publisher.messages[0]
    assert channel == handle.channel
    assert envelope["stream_id"] == handle.stream_id
    assert envelope["sequence"] == 1
    assert envelope["executionTargetId"] == "execution-target-1"
    assert envelope["marketDataTargetId"] == "market-data-target-1"
    assert envelope["payload"] == {"value": 2}
