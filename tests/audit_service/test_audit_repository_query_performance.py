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
