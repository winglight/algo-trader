from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.orders.config import OrdersServiceSettings
from ati_shared_sdk.common.trade_update import TradeUpdate
from src.orders.models import OrderRecord, OrderSide, OrderStatus
from src.orders.service import OrderExecutionService


class _Repo:
    def __init__(self, records: list[OrderRecord]) -> None:
        self._records = records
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


@pytest.mark.asyncio
async def test_persisted_order_pnl_is_recalculated_without_broker_io(monkeypatch):
    record = OrderRecord(symbol="MES", side=OrderSide.BUY, status=OrderStatus.FILLED)
    record.id = 1
    record.created_at = datetime.now(timezone.utc) - timedelta(days=2)
    record.filled_quantity = 1.0
    record.raw_payload = {"position_effect": "OPEN", "current_position": -1.0}

    class Repo(_Repo):
        async def aggregate_fill_metrics(self, order_id):
            return {"realized_pnl": -89.72}

    service = OrderExecutionService(repository=Repo([record]), settings=OrdersServiceSettings())

    async def unexpected_client():
        raise AssertionError("Retained fills must not require a broker connection")

    monkeypatch.setattr(service, "_ensure_ib_client", unexpected_client)
    await service._refresh_order_metrics(record.id)
    assert record.realized_pnl == -89.72
    assert record.pnl == -89.72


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
            "req_id": 33,
            "contract": {"symbol": "MNQ"},
        },
    )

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
async def test_late_unsolicited_exec_details_remains_retryable(monkeypatch):
    service = OrderExecutionService(
        repository=_Repo([]),
        settings=OrdersServiceSettings(),
    )  # type: ignore[arg-type]
    update = TradeUpdate(
        adapter_id="ibkr_paper",
        adapter_order_id="12345",
        event_time=datetime.now(timezone.utc) - timedelta(seconds=20),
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
