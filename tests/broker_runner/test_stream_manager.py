import asyncio
import logging
from typing import Any, AsyncIterator

import pytest

from ati_shared_sdk.common.broker.errors import BrokerError, BrokerConnectionError
from src.broker_runner.stream_manager import BrokerStreamManager


class _Publisher:
    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        self.messages.append((channel, payload))


async def _failing_iterator() -> AsyncIterator[dict[str, Any]]:
    raise BrokerConnectionError("transient stream failure")
    yield {}


async def _single_item_iterator(value: int) -> AsyncIterator[dict[str, Any]]:
    yield {"value": value}


async def _waiting_iterator() -> AsyncIterator[dict[str, Any]]:
    while True:
        await asyncio.sleep(1)
        yield {}


async def _permanent_market_data_error() -> AsyncIterator[dict[str, Any]]:
    raise BrokerError(
        "competing session",
        code="screener_market_data_competing_session",
        details={"nativeCode": 10197},
    )
    yield {}


@pytest.mark.asyncio
async def test_last_replay_keeps_complete_ordered_ranges_only_for_current_owner(monkeypatch):
    from src.broker_runner import stream_manager
    monkeypatch.setattr(stream_manager, "LAST_REPLAY_CAPACITY", 2)
    published = asyncio.Event()
    release = asyncio.Event()

    async def trades():
        for price in (26055.75, 26031.25, 26045.00):
            yield {"price": price}
        published.set()
        await release.wait()

    manager = BrokerStreamManager(adapter_id="ibkr_paper", channel_prefix="broker_runner", publisher=_Publisher())
    handle = await manager.start_stream("tick_by_tick", trades(), replayable=True, owner_id="mnq-owner")
    try:
        await asyncio.wait_for(published.wait(), 1)
        assert handle.replayable
        assert manager.replay(handle.stream_id, "different-owner", 2, 3) is None
        assert manager.replay(handle.stream_id, "mnq-owner", 1, 3) is None
        assert manager.replay(handle.stream_id, "mnq-owner", 2, 4) is None
        assert [item["payload"]["price"] for item in manager.replay(handle.stream_id, "mnq-owner", 2, 3)] == [
            26031.25, 26045.00]
    finally:
        await manager.stop_stream(handle.stream_id)
    assert manager.replay(handle.stream_id, "mnq-owner", 2, 3) is None


@pytest.mark.asyncio
async def test_unknown_business_error_never_calls_retry_factory():
    async def rejected():
        raise BrokerError('permission or invalid request',code='arbitrary_business_code')
        yield {}
    calls = []
    async def retry():
        calls.append(True)
        return _single_item_iterator(1)
    publisher = _Publisher()
    manager = BrokerStreamManager(adapter_id='test',channel_prefix='test',publisher=publisher)
    await manager.start_stream('realtime_price',rejected(),retry_factory=retry,retry_initial_delay=.01)
    await asyncio.sleep(.15)
    assert not calls
    assert publisher.messages[0][1]['payload']['status'] == 'ERROR'
    await manager.stop_all()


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
        if any(item[1].get("event_kind") == "data" for item in publisher.messages):
            break
        await asyncio.sleep(0.01)

    assert attempts == 2
    assert publisher.messages
    assert publisher.messages[0][1]["event_kind"] == "status"
    assert publisher.messages[0][1]["payload"]["status"] == "RETRYING"
    channel, envelope = next(
        item for item in publisher.messages if item[1]["event_kind"] == "data"
    )
    assert channel == handle.channel
    assert envelope["stream_id"] == handle.stream_id
    assert envelope["sequence"] == 2
    assert envelope["executionTargetId"] == "execution-target-1"
    assert envelope["marketDataTargetId"] == "market-data-target-1"
    assert envelope["payload"] == {"value": 2}


@pytest.mark.asyncio
async def test_stream_owner_heartbeat_and_orphan_recovery() -> None:
    manager = BrokerStreamManager(
        adapter_id="ibkr_paper",
        channel_prefix="broker_runner",
        publisher=None,
    )
    handle = await manager.start_stream(
        "scanner_snapshot",
        _waiting_iterator(),
        owner_id="screeners:session-1",
        heartbeat_timeout_seconds=0.05,
    )

    assert manager.active_stream_count == 1
    assert manager.active_stream_counts() == {"scanner_snapshot": 1}
    assert manager.heartbeat(handle.stream_id, "wrong-owner") is False
    assert manager.heartbeat(handle.stream_id, "screeners:session-1") is True
    await asyncio.sleep(0.08)
    assert manager.active_stream_count == 0
    assert manager.active_stream_counts() == {}
    assert manager.heartbeat(handle.stream_id, "screeners:session-1") is False


@pytest.mark.asyncio
async def test_owner_activation_prevents_first_pubsub_snapshot_loss() -> None:
    publisher = _Publisher()
    manager = BrokerStreamManager(
        adapter_id="ibkr_paper",
        channel_prefix="broker_runner",
        publisher=publisher,  # type: ignore[arg-type]
    )
    handle = await manager.start_stream(
        "scanner_snapshot",
        _single_item_iterator(1),
        owner_id="screeners:session-1",
        heartbeat_timeout_seconds=1.0,
        require_owner_activation=True,
    )

    await asyncio.sleep(0)
    assert handle.activation_required is True
    assert publisher.messages == []

    assert manager.heartbeat(handle.stream_id, "screeners:session-1") is True
    for _ in range(20):
        if publisher.messages:
            break
        await asyncio.sleep(0.01)

    assert publisher.messages[0][1]["payload"] == {"value": 1}


@pytest.mark.asyncio
async def test_permanent_screener_market_data_error_is_not_retried(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="src.broker_runner.stream_manager")
    publisher = _Publisher()
    manager = BrokerStreamManager(
        adapter_id="ibkr_paper",
        channel_prefix="broker_runner",
        publisher=publisher,  # type: ignore[arg-type]
    )
    retries = 0

    async def retry_factory() -> AsyncIterator[dict[str, Any]]:
        nonlocal retries
        retries += 1
        return _single_item_iterator(retries)

    await manager.start_stream(
        "realtime_price",
        _permanent_market_data_error(),
        retry_factory=retry_factory,
    )
    for _ in range(20):
        if publisher.messages:
            break
        await asyncio.sleep(0.01)

    assert retries == 0
    assert publisher.messages[0][1]["payload"] == {
        "status": "ERROR",
        "error": {
            "code": "screener_market_data_competing_session",
            "message": "competing session",
            "details": {"nativeCode": 10197},
        },
        "retryInSeconds": None,
    }
    record = next(
        item
        for item in caplog.records
        if item.message
        == "Broker stream stopped after permanent broker rejection"
    )
    assert record.levelno == logging.INFO
    assert record.error_code == "screener_market_data_competing_session"  # type: ignore[attr-defined]
    assert record.exc_info is None
