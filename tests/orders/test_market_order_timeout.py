from __future__ import annotations

import pytest

from ati_shared_sdk.common.orders import OrderSide
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, OrderSource, OrderStatus, OrderType
from src.orders.service import OrderExecutionService


class _Repo:
    def __init__(self, record: OrderRecord) -> None:
        self._record = record

    async def get_by_id(self, order_id: int) -> OrderRecord | None:
        if self._record.id != order_id:
            return None
        return self._record


@pytest.mark.asyncio
async def test_market_order_timeout_cancels_without_waiting_for_broker_identifier() -> None:
    record = OrderRecord(
        adapter_id="ibkr_paper",
        id=1,
        symbol="M2K",
        side=OrderSide.SELL,
        quantity=1.0,
        order_type=OrderType.MARKET,
        order_source=OrderSource.RISK,
        status=OrderStatus.SUBMITTED,
    )
    service = OrderExecutionService(
        repository=_Repo(record),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(market_auto_cancel_delay_seconds=0.0),
    )
    cancelled: list[tuple[int, str | None, bool]] = []

    async def _sync_with_broker(**_kwargs):
        return None

    async def _cancel_order(
        order_id: int,
        *,
        reason: str | None = None,
        wait_for_identifier: bool = True,
    ):
        cancelled.append((order_id, reason, wait_for_identifier))
        record.status = OrderStatus.API_CANCELLED
        return record

    service.sync_with_broker = _sync_with_broker  # type: ignore[method-assign]
    service.cancel_order = _cancel_order  # type: ignore[method-assign]

    await service._auto_cancel_market_order(1)

    assert cancelled == [(1, "market_auto_timeout", False)]
