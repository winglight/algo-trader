from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone

import pytest

from src.audit_service import repository as repository_module
from src.audit_service.repository import AuditRepository
from src.audit_service.schemas import AuditEvent


def _event(event_id: str) -> AuditEvent:
    return AuditEvent(
        event_id=event_id,
        event_name="strategy.tick",
        event_time=datetime.now(timezone.utc),
        service="strategy",
        stage="strategy",
        level="info",
    )


@pytest.mark.asyncio
async def test_event_filter_does_not_block_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    repository = AuditRepository()
    await repository.ingest([_event("event-1")])
    original = repository_module._filter_event_snapshot

    def slow_filter(*args, **kwargs):
        time.sleep(0.05)
        return original(*args, **kwargs)

    monkeypatch.setattr(repository_module, "_filter_event_snapshot", slow_filter)

    query = asyncio.create_task(
        repository.query_events(from_time=None, to_time=None, strategy_id=None)
    )
    await asyncio.sleep(0.005)

    assert not query.done()
    assert len(await query) == 1


@pytest.mark.asyncio
async def test_concurrent_identical_event_queries_share_one_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = AuditRepository()
    await repository.ingest([_event("event-1")])
    original = repository_module._filter_event_snapshot
    calls = 0

    def counted_filter(*args, **kwargs):
        nonlocal calls
        calls += 1
        time.sleep(0.02)
        return original(*args, **kwargs)

    monkeypatch.setattr(repository_module, "_filter_event_snapshot", counted_filter)

    first, second = await asyncio.gather(
        repository.query_events(from_time=None, to_time=None, strategy_id=None),
        repository.query_events(from_time=None, to_time=None, strategy_id=None),
    )

    assert calls == 1
    assert [item.event_id for item in first] == ["event-1"]
    assert [item.event_id for item in second] == ["event-1"]


@pytest.mark.asyncio
async def test_ingest_classification_does_not_block_reads(monkeypatch):
    repository = AuditRepository()
    await repository.ingest([_event("existing")])
    original = repository_module.detect_issues
    def slow_analysis(events):
        time.sleep(0.1)
        return original(events)
    monkeypatch.setattr(repository_module, "detect_issues", slow_analysis)
    ingestion = asyncio.create_task(repository.ingest([_event("new")]))
    await asyncio.sleep(0.01)
    assert not ingestion.done()
    assert [event.event_id for event in await repository.query_events(
        from_time=None, to_time=None, strategy_id=None)] == ["existing"]
    assert await ingestion == (1, 0, 0)


@pytest.mark.asyncio
async def test_ingest_id_index_tracks_retention_and_duplicates():
    repository = AuditRepository(retention_limit=1000)
    await repository.ingest([_event(str(i)) for i in range(1001)])
    assert "0" not in repository._event_ids
    assert len(repository._event_ids) == 1000
    assert await repository.ingest([_event("1000"), _event("0"), _event("0")]) == (1, 2, 0)
    assert repository._event_ids == {event.event_id for event in repository._events}
