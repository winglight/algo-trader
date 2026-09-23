from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.orders.config import OrdersServiceSettings
from ati_shared_sdk.common.trade_update import TradeUpdate
from src.orders.models import OrderRecord, OrderSide, OrderStatus
from src.orders.service import OrderExecutionError, OrderExecutionService


class _Repo:
    def __init__(self, records: list[OrderRecord]) -> None:
        self._records = records
        self.lookback_calls: list[float] = []

    async def list_orders_missing_trade_metrics(self, *, lookback_hours: float = 24.0, **_: object):
        self.lookback_calls.append(float(lookback_hours))
        return list(self._records)

    async def get_by_id(self, order_id):
        return next((record for record in self._records if record.id == order_id), None)

    async def aggregate_fill_metrics(self, order_id):
        return None

    async def list_filled_orders_for_attribution(self, **kwargs):
        return []

    async def update_fields(self, order_id, fields):
        record = await self.get_by_id(order_id)
        for key, value in fields.items():
            setattr(record, key, value)
        return record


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


@pytest.mark.asyncio
async def test_manual_sync_recovers_persisted_pnl_without_broker_replay(monkeypatch):
    record = _build_record(datetime.now(timezone.utc) - timedelta(days=2))
    record.raw_payload = {"position_effect": "OPEN", "current_position": -1.0}

    class Repo(_Repo):
        async def aggregate_fill_metrics(self, order_id):
            return {"realized_pnl": -89.72}

    repository = Repo([record])
    service = OrderExecutionService(repository=repository, settings=OrdersServiceSettings())

    async def client():
        return _Client()

    monkeypatch.setattr(service, "_ensure_ib_client", client)
    result = await service.sync_with_broker(include_stale=True)
    assert [item.id for item in result] == [record.id]
    assert record.realized_pnl == -89.72
    assert record.pnl == -89.72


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
async def test_sync_with_broker_marks_polled_updates_as_non_retrying_replay(
    monkeypatch,
    caplog,
):
    repository = _Repo([])
    update = TradeUpdate(
        adapter_id="ibkr_paper",
        adapter_order_id="17780",
        event_time=datetime.now(timezone.utc) - timedelta(hours=2),
        message={"source": "poll.executions", "contract": {"symbol": "MNQ"}},
    )
    client = _Client([update])
    service = OrderExecutionService(
        repository=repository,
        settings=OrdersServiceSettings(),
    )  # type: ignore[arg-type]
    observed_suppress_retry: list[bool] = []

    async def _fake_ensure_client():
        return client

    async def _fake_handle_trade_update(polled_update):
        observed_suppress_retry.append(bool(polled_update.suppress_retry))
        return None

    monkeypatch.setattr(service, "_ensure_ib_client", _fake_ensure_client)
    monkeypatch.setattr(service, "handle_trade_update", _fake_handle_trade_update)

    with caplog.at_level("INFO", logger="src.orders.service"):
        updated = await service.sync_with_broker()

    assert updated == []
    assert observed_suppress_retry == [True]
    assert "skipped 1 replay updates without local orders" in caplog.text
    assert "Failed contextual match for trade update" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["execDetailsEvent", "commissionReportEvent"])
async def test_historical_execution_callback_is_non_retrying_after_transport(
    monkeypatch,
    caplog,
    source,
):
    service = OrderExecutionService(
        repository=_Repo([]),
        settings=OrdersServiceSettings(),
    )  # type: ignore[arg-type]
    update = TradeUpdate(
        adapter_id="ibkr_paper",
        adapter_order_id="0",
        event_time=datetime.now(timezone.utc) - timedelta(hours=2),
        message={
            "source": source,
            "contract": {"symbol": "MNQ"},
        },
    )
    service._last_broker_sync_started_at = datetime.now(timezone.utc)  # noqa: SLF001

    async def _no_match(_update):
        return None

    async def _unexpected(*_args, **_kwargs):
        raise AssertionError("historical replay must not be buffered or retried")

    monkeypatch.setattr(service, "_locate_order", _no_match)
    monkeypatch.setattr(service, "_cache_trade_update", _unexpected)
    monkeypatch.setattr(service, "_schedule_unmatched_retry", _unexpected)

    with caplog.at_level("WARNING", logger="src.orders.service"):
        result = await service.handle_trade_update(update)

    assert result is None
    assert update.suppress_retry is True
    assert "Failed contextual match for trade update" not in caplog.text


@pytest.mark.asyncio
async def test_live_exec_details_after_sync_boundary_remains_retryable(monkeypatch):
    service = OrderExecutionService(
        repository=_Repo([]),
        settings=OrdersServiceSettings(),
    )  # type: ignore[arg-type]
    service._last_broker_sync_started_at = (  # noqa: SLF001
        datetime.now(timezone.utc) - timedelta(seconds=5)
    )
    update = TradeUpdate(
        adapter_id="ibkr_paper",
        adapter_order_id="12345",
        event_time=datetime.now(timezone.utc),
        message={"source": "execDetailsEvent", "contract": {"symbol": "MNQ"}},
    )

    async def _no_match(_update):
        return None

    observed: dict[str, bool] = {}

    async def _cache(realtime_update):
        observed["suppressed"] = bool(realtime_update.suppress_retry)
        return True

    async def _retry(_update):
        observed["retried"] = True

    monkeypatch.setattr(service, "_locate_order", _no_match)
    monkeypatch.setattr(service, "_cache_trade_update", _cache)
    monkeypatch.setattr(service, "_schedule_unmatched_retry", _retry)

    assert await service.handle_trade_update(update) is None
    assert observed == {"suppressed": False, "retried": True}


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
