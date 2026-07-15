from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.orders.config import OrdersServiceSettings
from src.common.trade_update import TradeUpdate
from src.orders.models import OrderRecord, OrderSide, OrderStatus
from src.orders.service import OrderExecutionError, OrderExecutionService


class _Repo:
    def __init__(self, records: list[OrderRecord]) -> None:
        self._records = records
        self.lookback_calls: list[float] = []

    async def list_orders_missing_trade_metrics(self, *, lookback_hours: float = 24.0, **_: object):
        self.lookback_calls.append(float(lookback_hours))
        return list(self._records)


class _Client:
    def __init__(self, execution_updates: list[TradeUpdate] | None = None) -> None:
        self.execution_since: list[datetime | None] = []
        self.completed_polls = 0
        self._execution_updates = list(execution_updates or [])

    async def request_open_orders(self):
        return []

    async def request_completed_orders(self):
        self.completed_polls += 1
        return []

    async def request_executions(self, since: datetime | None = None):
        self.execution_since.append(since)
        return list(self._execution_updates)


class _FailingClient:
    async def request_open_orders(self):
        raise RuntimeError("open orders unavailable")

    async def request_completed_orders(self):
        raise RuntimeError("completed orders unavailable")

    async def request_executions(self, since: datetime | None = None):
        raise RuntimeError("executions unavailable")


class _ExecutionFailingClient:
    def __init__(self) -> None:
        self.execution_since: list[datetime | None] = []

    async def request_open_orders(self):
        return []

    async def request_completed_orders(self):
        return []

    async def request_executions(self, since: datetime | None = None):
        self.execution_since.append(since)
        raise RuntimeError("executions unavailable")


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
    assert len(client.execution_since) == 2
    assert client.execution_since[-1] is None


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
    assert client.execution_since == [None]


@pytest.mark.asyncio
async def test_sync_with_broker_temporarily_disables_unmatched_age_cutoff(monkeypatch):
    record = _build_record(datetime.now(timezone.utc) - timedelta(hours=2))
    repository = _Repo([record])
    update = TradeUpdate(
        adapter_id="ibkr_paper",
        adapter_order_id="123",
        event_time=datetime.now(timezone.utc) - timedelta(hours=2),
        message={"source": "poll.executions", "contract": {"symbol": "MES"}},
    )
    client = _Client([update])
    settings = OrdersServiceSettings(max_unmatched_update_age_seconds=60.0)
    service = OrderExecutionService(repository=repository, settings=settings)  # type: ignore[arg-type]
    observed_windows: list[object] = []

    async def _fake_ensure_client():
        return client

    async def _fake_handle_trade_update(_update):
        observed_windows.append(service._max_unmatched_update_window)  # noqa: SLF001
        return None

    monkeypatch.setattr(service, "_ensure_ib_client", _fake_ensure_client)
    monkeypatch.setattr(service, "handle_trade_update", _fake_handle_trade_update)

    await service.sync_with_broker()

    assert observed_windows
    assert all(window is None for window in observed_windows)
    assert service._max_unmatched_update_window == timedelta(seconds=60)  # noqa: SLF001


@pytest.mark.asyncio
async def test_sync_with_broker_fails_when_all_broker_polls_fail(monkeypatch):
    repository = _Repo([])
    client = _FailingClient()
    service = OrderExecutionService(
        repository=repository,
        settings=OrdersServiceSettings(),
    )  # type: ignore[arg-type]

    async def _fake_ensure_client():
        return client

    monkeypatch.setattr(service, "_ensure_ib_client", _fake_ensure_client)

    with pytest.raises(OrderExecutionError, match="broker_sync_poll_failed"):
        await service.sync_with_broker()


@pytest.mark.asyncio
async def test_sync_with_broker_requires_execution_poll_for_missing_metrics(monkeypatch):
    record = _build_record(datetime.now(timezone.utc) - timedelta(minutes=10))
    repository = _Repo([record])
    client = _ExecutionFailingClient()
    service = OrderExecutionService(
        repository=repository,
        settings=OrdersServiceSettings(),
    )  # type: ignore[arg-type]

    async def _fake_ensure_client():
        return client

    monkeypatch.setattr(service, "_ensure_ib_client", _fake_ensure_client)

    with pytest.raises(OrderExecutionError, match="broker_sync_execution_poll_failed"):
        await service.sync_with_broker()

    assert client.execution_since
