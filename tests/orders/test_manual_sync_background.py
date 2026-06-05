from __future__ import annotations

import asyncio

import pytest

from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, OrderStatus
from src.orders.service import OrderExecutionService


class _DummyRepository:
    pass


class _CapturePublisher:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def publish(self, channel: str, payload: dict[str, object]) -> None:
        self.calls.append((channel, dict(payload)))


@pytest.mark.asyncio
async def test_start_manual_sync_publishes_completion_event(monkeypatch):
    publisher = _CapturePublisher()
    service = OrderExecutionService(
        repository=_DummyRepository(),
        settings=OrdersServiceSettings(),
        publisher=publisher,  # type: ignore[arg-type]
    )

    async def _fake_sync(**_: object):
        await asyncio.sleep(0.01)
        return [object(), object()]

    monkeypatch.setattr(service, "sync_with_broker", _fake_sync)

    job_id, started = await service.start_manual_sync_with_broker(
        trigger="api", request_id="req-123"
    )

    assert started is True
    task = service._manual_sync_task  # type: ignore[attr-defined]
    assert task is not None
    await asyncio.wait_for(task, timeout=1.0)

    assert publisher.calls
    channel, payload = publisher.calls[0]
    assert channel == "orders.sync"
    assert payload["event"] == "orders.sync.completed"
    assert payload["job_id"] == job_id
    assert payload["status"] == "succeeded"
    assert payload["updated_count"] == 2
    assert payload["request_id"] == "req-123"


@pytest.mark.asyncio
async def test_start_manual_sync_returns_existing_job_when_running(monkeypatch):
    publisher = _CapturePublisher()
    service = OrderExecutionService(
        repository=_DummyRepository(),
        settings=OrdersServiceSettings(),
        publisher=publisher,  # type: ignore[arg-type]
    )

    sync_started = asyncio.Event()
    release_sync = asyncio.Event()

    async def _blocking_sync(**_: object):
        sync_started.set()
        await release_sync.wait()
        return []

    monkeypatch.setattr(service, "sync_with_broker", _blocking_sync)

    first_job_id, first_started = await service.start_manual_sync_with_broker()
    assert first_started is True
    await asyncio.wait_for(sync_started.wait(), timeout=1.0)

    second_job_id, second_started = await service.start_manual_sync_with_broker()
    assert second_started is False
    assert second_job_id == first_job_id

    release_sync.set()
    task = service._manual_sync_task  # type: ignore[attr-defined]
    assert task is not None
    await asyncio.wait_for(task, timeout=1.0)


@pytest.mark.asyncio
async def test_manual_sync_schedules_delayed_metrics_followup_when_commission_missing(monkeypatch):
    service = OrderExecutionService(
        repository=_DummyRepository(),
        settings=OrdersServiceSettings(),
    )
    service._metrics_followup_sync_delay = 0.0
    calls: list[dict[str, object]] = []

    async def _fake_sync(**kwargs: object):
        calls.append(dict(kwargs))
        if len(calls) == 1:
            return [
                OrderRecord(
                    id=7295,
                    symbol="MNQ",
                    status=OrderStatus.FILLED,
                    filled_quantity=1.0,
                    commission=None,
                )
            ]
        return []

    monkeypatch.setattr(service, "sync_with_broker", _fake_sync)

    _, started = await service.start_manual_sync_with_broker(trigger="api")
    assert started is True
    first_task = service._manual_sync_task  # type: ignore[attr-defined]
    assert first_task is not None
    await asyncio.wait_for(first_task, timeout=1.0)

    for _ in range(20):
        if len(calls) >= 2:
            break
        await asyncio.sleep(0)

    second_task = service._manual_sync_task  # type: ignore[attr-defined]
    if second_task is not None:
        await asyncio.wait_for(second_task, timeout=1.0)

    assert len(calls) == 2
    assert calls[1]["lookback"].total_seconds() == 300
    assert calls[1]["match_window"].total_seconds() == 1200


@pytest.mark.asyncio
async def test_manual_sync_does_not_repeat_metrics_followup(monkeypatch):
    service = OrderExecutionService(
        repository=_DummyRepository(),
        settings=OrdersServiceSettings(),
    )
    service._metrics_followup_sync_delay = 0.0
    calls = 0

    async def _fake_sync(**_: object):
        nonlocal calls
        calls += 1
        return [
            OrderRecord(
                id=7295,
                symbol="MNQ",
                status=OrderStatus.FILLED,
                filled_quantity=1.0,
                commission=None,
            )
        ]

    monkeypatch.setattr(service, "sync_with_broker", _fake_sync)

    _, started = await service.start_manual_sync_with_broker(trigger="api:metrics_followup")
    assert started is True
    task = service._manual_sync_task  # type: ignore[attr-defined]
    assert task is not None
    await asyncio.wait_for(task, timeout=1.0)
    await asyncio.sleep(0)

    assert calls == 1
    assert service._metrics_followup_sync_task is None  # type: ignore[attr-defined]
