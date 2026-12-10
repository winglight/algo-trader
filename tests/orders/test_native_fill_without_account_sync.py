from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.common.trade_update import TradeUpdate
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, OrderStatus, OrderType
from src.orders.service import OrderExecutionService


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


@pytest.mark.asyncio
async def test_filled_flush_does_not_read_broker_history_when_trade_metrics_missing(monkeypatch):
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
        return []

    monkeypatch.setattr(service, "sync_with_broker", _capture_followup)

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
