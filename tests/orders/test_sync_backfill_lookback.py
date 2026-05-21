from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, OrderSide, OrderStatus
from src.orders.service import OrderExecutionService


class _Repo:
    def __init__(self, records: list[OrderRecord]) -> None:
        self._records = records
        self.lookback_calls: list[float] = []

    async def list_orders_missing_trade_metrics(self, *, lookback_hours: float = 24.0, **_: object):
        self.lookback_calls.append(float(lookback_hours))
        return list(self._records)


class _Client:
    def __init__(self) -> None:
        self.execution_since: list[datetime | None] = []
        self.completed_polls = 0

    async def request_open_orders(self):
        return []

    async def request_completed_orders(self):
        self.completed_polls += 1
        return []

    async def request_executions(self, since: datetime | None = None):
        self.execution_since.append(since)
        return []


def _build_record(created_at: datetime) -> OrderRecord:
    record = OrderRecord(symbol="MES", side=OrderSide.BUY, status=OrderStatus.FILLED)
    record.id = 1
    record.created_at = created_at
    record.filled_quantity = 1.0
    record.realized_pnl = None
    record.pnl = None
    return record


@pytest.mark.asyncio
async def test_sync_with_broker_include_stale_disables_24h_backfill_cutoff(monkeypatch):
    record = _build_record(datetime.now(timezone.utc) - timedelta(days=2))
    repository = _Repo([record])
    client = _Client()
    service = OrderExecutionService(repository=repository, settings=OrdersServiceSettings())  # type: ignore[arg-type]

    async def _fake_ensure_client():
        return client

    monkeypatch.setattr(service, "_ensure_ib_client", _fake_ensure_client)

    updated = await service.sync_with_broker(include_stale=True)

    assert updated == []
    assert repository.lookback_calls == [0.0]
    assert client.completed_polls == 1
    assert len(client.execution_since) == 1


@pytest.mark.asyncio
async def test_sync_with_broker_default_keeps_24h_backfill_cutoff(monkeypatch):
    repository = _Repo([])
    client = _Client()
    service = OrderExecutionService(repository=repository, settings=OrdersServiceSettings())  # type: ignore[arg-type]

    async def _fake_ensure_client():
        return client

    monkeypatch.setattr(service, "_ensure_ib_client", _fake_ensure_client)

    updated = await service.sync_with_broker(include_stale=False)

    assert updated == []
    assert repository.lookback_calls == [24.0]
    assert client.completed_polls == 1
