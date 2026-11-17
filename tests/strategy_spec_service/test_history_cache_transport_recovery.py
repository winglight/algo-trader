"""BUG-862: a read-only cache outage must not become a terminal strategy error."""
import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from redis.exceptions import AuthenticationError, ConnectionError, ResponseError, TimeoutError

from src.strategy_spec_service.service import StrategySpecService
from tests.strategy_spec_service.test_runtime_risk_gate import _RuntimeTriggerRepository


def runtime(error):
    deployment = {
        "deployment_id": 16, "package_id": 9, "version_id": 24,
        "status": "running", "run_id": "original-run",
        "runtime_state": {"lastProcessedBarTimestamps": {"MNQ|bar_5m": "2026-11-17T04:40:00Z"}},
    }
    repository = _RuntimeTriggerRepository(deployment)
    service = StrategySpecService(repository=repository)
    service._history_bar_cache.read_bars = AsyncMock(side_effect=error)
    return service, repository, deployment


async def read(service):
    return await service._load_pending_closed_cached_bars(
        symbol="MNQ", timeframe="5m", processed_at=datetime(2026, 11, 17, 4, 40, tzinfo=timezone.utc),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ConnectionError("reset by peer"), TimeoutError("timeout")])
async def test_cache_transport_failure_waits_for_next_bar_then_recovers(error):
    service, repository, deployment = runtime(error)
    first = asyncio.Event()
    calls = 0

    async def once(_deployment_id):
        nonlocal calls
        calls += 1
        if calls == 1:
            first.set()
            await read(service)
        else:
            service._history_bar_cache.read_bars.side_effect = None
            service._history_bar_cache.read_bars.return_value = []
            assert await read(service) == []
            deployment["status"] = "stopped"  # end the isolated test, never a real deployment

    service._run_deployment_once = once
    service._wake_deployment_runtime(16)
    task = asyncio.create_task(service._run_deployment_loop(16))
    try:
        await asyncio.wait_for(first.wait(), .5)
        await asyncio.sleep(0)
        assert not task.done(), "a temporary cache outage terminated the runtime"
        assert deployment["status"] == "running"
        assert calls == 1
        assert deployment["runtime_state"]["lastProcessedBarTimestamps"] == {"MNQ|bar_5m": "2026-11-17T04:40:00Z"}
        assert any(e["event_name"] == "strategy_spec.runtime.recoverable_error" for e in repository.events)
        assert not any(e["event_name"] == "strategy_spec.runtime.failed" for e in repository.events)
        service._wake_deployment_runtime(16)
        await asyncio.wait_for(task, .5)
        assert calls == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [AuthenticationError("denied"), ResponseError("invalid command"), ValueError("bad bar")])
async def test_nontransport_cache_failure_is_not_reclassified(error):
    service, _, _ = runtime(error)
    with pytest.raises(type(error)) as raised:
        await read(service)
    assert raised.value is error
    assert not service._is_recoverable_runtime_error(error)


@pytest.mark.asyncio
async def test_redis_failure_outside_cache_read_remains_terminal():
    service, repository, deployment = runtime(None)
    service._run_deployment_once = AsyncMock(side_effect=ConnectionError("unknown operation outcome"))
    service._wake_deployment_runtime(16)
    await service._run_deployment_loop(16)
    assert deployment["status"] == "error"
    assert any(e["event_name"] == "strategy_spec.runtime.failed" for e in repository.events)


@pytest.mark.asyncio
async def test_stop_during_cache_outage_prevents_another_evaluation():
    service, repository, deployment = runtime(ConnectionError("reset by peer"))

    async def once(_deployment_id):
        await read(service)

    service._run_deployment_once = AsyncMock(side_effect=once)
    recorded = asyncio.Event()
    original = service._record_recoverable_runtime_error

    async def record(*args):
        await original(*args)
        recorded.set()

    service._record_recoverable_runtime_error = record
    service._wake_deployment_runtime(16)
    task = asyncio.create_task(service._run_deployment_loop(16))
    try:
        await asyncio.wait_for(recorded.wait(), .5)
        deployment["status"] = "stopped"
        service._wake_deployment_runtime(16)
        await asyncio.wait_for(task, .5)
        assert service._run_deployment_once.await_count == 1
        assert not any(e["event_name"] == "strategy_spec.runtime.failed" for e in repository.events)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
