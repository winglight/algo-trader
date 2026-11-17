"""Independent replay registrations must not queue behind every peer roundtrip."""
import asyncio

import pytest

from tests.strategy_spec_service.test_risk_replay_projection_isolation import setup_service
from tests.strategy_spec_service.test_runtime_risk_gate import _deployment_row


@pytest.mark.asyncio
async def test_replay_overlaps_independent_registrations_with_bounded_pressure():
    rows = [_deployment_row(deployment_id=i) for i in range(1, 10)]
    service, repository, risk, _ = setup_service(rows)
    first_wave, release = asyncio.Event(), asyncio.Event()
    active, maximum, seen = 0, 0, []

    async def register(payload):
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        seen.append(payload['metadata']['deploymentId'])
        if len(seen) == 4:
            first_wave.set()
        try:
            await release.wait()
        finally:
            active -= 1

    risk.register_spec_runtime.side_effect = register
    task = asyncio.create_task(service.synchronize_running_risk_spec_runtime())
    try:
        await asyncio.wait_for(first_wave.wait(), 1)
        for _ in range(10):
            await asyncio.sleep(0)
        assert len(seen) == maximum == 4
        assert not task.done()
        release.set()
        assert await asyncio.wait_for(task, 1) is True
        assert sorted(seen) == list(range(1, 10)) and active == 0
        repository.update_deployment_runtime.assert_not_awaited()
        assert repository.events == []
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_replay_cancellation_drains_all_inflight_registrations():
    service, _, risk, _ = setup_service([_deployment_row(deployment_id=i) for i in range(1, 10)])
    started, blocked = asyncio.Event(), asyncio.Event()
    active, completed = set(), []

    async def register(payload):
        identifier = payload['metadata']['deploymentId']
        active.add(identifier)
        if len(active) == 4:
            started.set()
        try:
            await blocked.wait()
            completed.append(identifier)
        finally:
            active.remove(identifier)

    risk.register_spec_runtime.side_effect = register
    task = asyncio.create_task(service.synchronize_running_risk_spec_runtime())
    try:
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not active and not completed
        assert risk.register_spec_runtime.await_count == 4
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
