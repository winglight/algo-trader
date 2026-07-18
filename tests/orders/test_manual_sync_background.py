from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.common.trade_update import TradeUpdate
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, OrderStatus, OrderType
from src.orders.service import OrderExecutionService


class _DummyRepository:
    pass


class _FlushRepository:
    def __init__(self, record: OrderRecord) -> None:
        self.record = record

    async def update_fields(self, order_id: int, fields: dict[str, object]):
        if order_id != self.record.id:
            return None
        for key, value in fields.items():
            setattr(self.record, key, value)
        self.record.updated_at = datetime.now(timezone.utc)
        return self.record

    async def get_by_id(self, order_id: int):
        if order_id != self.record.id:
            return None
        return self.record

    async def list_filled_orders_for_attribution(self, **_: object):
        return [self.record] if self.record.status is OrderStatus.FILLED else []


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
async def test_manual_sync_does_not_schedule_timed_followup_when_metrics_missing(monkeypatch):
    service = OrderExecutionService(
        repository=_DummyRepository(),
        settings=OrdersServiceSettings(),
    )
    calls: list[dict[str, object]] = []

    async def _fake_sync(**kwargs: object):
        calls.append(dict(kwargs))
        return [
            OrderRecord(
                adapter_id="ibkr_paper",
                id=7295,
                symbol="MNQ",
                status=OrderStatus.FILLED,
                filled_quantity=1.0,
                commission=None,
            )
        ]

    monkeypatch.setattr(service, "sync_with_broker", _fake_sync)

    _, started = await service.start_manual_sync_with_broker(trigger="api")
    assert started is True
    first_task = service._manual_sync_task  # type: ignore[attr-defined]
    assert first_task is not None
    await asyncio.wait_for(first_task, timeout=1.0)

    await asyncio.sleep(0)

    assert len(calls) == 1


@pytest.mark.asyncio
async def test_filled_flush_does_not_call_manual_sync_when_trade_metrics_missing(monkeypatch):
    record = OrderRecord(
        adapter_id="ibkr_paper",
        id=91,
        symbol="MNQ",
        side=OrderSide.SELL,
        status=OrderStatus.SUBMITTED,
        order_type=OrderType.MARKET,
        quantity=1.0,
        filled_quantity=0.0,
        remaining_quantity=1.0,
    )
    repository = _FlushRepository(record)
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    calls: list[dict[str, object]] = []

    async def _capture_followup(**kwargs: object):
        calls.append(dict(kwargs))
        return "followup", True

    monkeypatch.setattr(service, "start_manual_sync_with_broker", _capture_followup)

    await service._buffer_order_update(
        record,
        {
            "status": OrderStatus.FILLED,
            "filled_quantity": 1.0,
            "remaining_quantity": 0.0,
            "avg_fill_price": 30693.0,
            "fill_price": 30693.0,
        },
        datetime.now(timezone.utc),
        TradeUpdate(
            adapter_id="ibkr_paper",
            adapter_order_id="206",
            status="Filled",
            filled=1.0,
            remaining=0.0,
            avg_fill_price=30693.0,
            event_time=datetime.now(timezone.utc),
            message={"source": "poll.executions"},
        ),
    )
    await service._flush_order_updates()

    await asyncio.sleep(0)

    assert calls == []
