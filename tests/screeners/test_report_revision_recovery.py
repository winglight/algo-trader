"""Recovery of compact recommendations without re-running the live scanner."""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from src.screeners.compiler import ScreenerDefinition
from src.screeners.recommendations import RecommendationObservation
from src.screeners.runtime_coordinator import RuntimeCoordinator, _Worker
from tests.screeners.test_compiler import _definition
from tests.screeners.test_runtime_coordinator import FakeRuntimeBroker, MemoryRuntimeRepository, _plan, _settings


def isolated_worker(repository):
    definition = ScreenerDefinition.model_validate(_definition())
    clock = [datetime(2026, 8, 11, 14, tzinfo=timezone.utc)]
    coordinator = RuntimeCoordinator(
        settings=_settings(), repository=repository, broker_runner=FakeRuntimeBroker(),
        redis=None, clock=lambda: clock[0],
    )
    return _Worker(coordinator, definition, _plan(definition), run_id="run-1"), clock


@pytest.mark.asyncio
async def test_archive_retry_keeps_observation_keys_and_write_order_after_an_uncertain_commit():
    repository = MemoryRuntimeRepository()
    committed = {}
    uncertain = True

    async def write(run_id, observations):
        nonlocal uncertain
        for item in observations:
            committed.setdefault(item.observation_key, (run_id, item))
        if uncertain:
            uncertain = False
            raise RuntimeError("commit acknowledgement lost")

    repository.append_recommendations = AsyncMock(side_effect=write)
    worker, clock = isolated_worker(repository)
    first = RecommendationObservation("conid:1", "WATCHING", {"rank": 1}, {"symbol": "A"})
    second = RecommendationObservation("conid:1", "FILTERED", {"rank": 1}, {"symbol": "A"})

    await worker._queue_recommendations([first])
    await worker._queue_recommendations([second])
    assert repository.append_recommendations.await_count == 1
    assert worker.report_archive_error_count == 1
    assert list(committed) == [first.observation_key]

    clock[0] += timedelta(seconds=1)
    await worker._flush_recommendations()
    writes = repository.append_recommendations.await_args_list
    assert [call.args[1][0].observation_key for call in writes] == [
        first.observation_key, first.observation_key, second.observation_key,
    ]
    assert list(committed) == [first.observation_key, second.observation_key]
    assert not worker.pending_recommendations


@pytest.mark.asyncio
async def test_archive_outage_only_marks_the_session_and_does_not_disable_rule_trigger():
    import asyncio

    class UnavailableArchive(MemoryRuntimeRepository):
        async def append_recommendations(self, run_id, observations):
            raise RuntimeError("archive unavailable")

    repository = UnavailableArchive()
    definition = ScreenerDefinition.model_validate(_definition())
    actions = AsyncMock()
    coordinator = RuntimeCoordinator(
        settings=_settings(), repository=repository, broker_runner=FakeRuntimeBroker(),
        redis=None, action_coordinator=actions,
        clock=lambda: datetime(2026, 8, 11, 14, 0, 2, tzinfo=timezone.utc),
    )
    await coordinator.start(definition=definition, plan=_plan(definition))
    try:
        await asyncio.wait_for(repository.event_created.wait(), timeout=2)
        assert repository.events[0]["payload"]["symbol"] == "TEST"
        actions.handle_event.assert_awaited_once()
        assert coordinator._workers[definition.id].report_archive_error_count == 1
        assert repository.state == "RUNNING"
    finally:
        await coordinator.stop(definition.id)
        await coordinator.close()


@pytest.mark.asyncio
async def test_lost_recommendations_add_one_coverage_gap_marker(monkeypatch):
    repository = MemoryRuntimeRepository()
    repository.append_recommendations = AsyncMock(side_effect=RuntimeError("archive unavailable"))
    worker, clock = isolated_worker(repository)
    monkeypatch.setattr("src.screeners.runtime_coordinator.RECOMMENDATION_WRITE_QUEUE_LIMIT", 1)
    first = RecommendationObservation("conid:1", "WATCHING", {}, {"symbol": "A"})
    await worker._queue_recommendations([first])
    await worker._queue_recommendations([first])
    await worker._queue_recommendations([first])
    repository.append_recommendations.side_effect = None
    clock[0] += timedelta(seconds=1)
    await worker._flush_recommendations()
    writes = repository.append_recommendations.await_args_list
    assert [call.args[1][0].status for call in writes] == ["WATCHING", "WATCHING", "REPORT_WRITE_GAP"]
