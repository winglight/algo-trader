from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.common.trade_update import TradeUpdate
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderFillRecord, OrderRecord, OrderStatus
from src.orders.service import OrderExecutionService


class _FillRepository:
    def __init__(self, fill: OrderFillRecord) -> None:
        self._fill = fill

    async def get_fill_by_exec_id(self, exec_id: str) -> OrderFillRecord | None:
        if exec_id == self._fill.exec_id:
            return self._fill
        return None

    async def move_fill_to_order(self, exec_id: str, new_order_id: int):  # pragma: no cover - guard
        raise AssertionError("move_fill_to_order should not be called")


class _EmptyRepository:
    pass


@pytest.mark.asyncio
async def test_record_order_fill_does_not_move_existing_exec_between_orders() -> None:
    existing_fill = OrderFillRecord(
        order_id=101,
        exec_id="exec-1",
        fill_time=datetime.now(timezone.utc),
        quantity=1.0,
        price=100.0,
    )
    service = OrderExecutionService(
        repository=_FillRepository(existing_fill),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    order = OrderRecord(id=202, symbol="MNQ")
    update = TradeUpdate(
        ib_order_id="200",
        message={
            "fill": {
                "execution": {
                    "execId": "exec-1",
                    "time": "20260210 12:00:00",
                    "shares": 1,
                    "price": 100.0,
                    "symbol": "MNQ",
                }
            }
        },
    )

    changed, _, tracked, belongs_to_other_order = await service._record_order_fill(order, update)

    assert changed is False
    assert tracked is True
    assert belongs_to_other_order is True


class _ApplyRepository(_FillRepository):
    async def get_by_ib_order_id(self, ib_order_id: str):
        return None

    async def aggregate_fill_metrics(self, order_id: int):  # pragma: no cover - not used in this scenario
        return None


class _TerminalGuardRepository(_ApplyRepository):
    async def insert_fill(self, record):  # pragma: no cover - guard
        raise AssertionError("insert_fill should not be called for stale terminal orders")


@pytest.mark.asyncio
async def test_apply_trade_update_ignores_state_when_fill_exec_belongs_to_other_order() -> None:
    existing_fill = OrderFillRecord(
        order_id=101,
        exec_id="exec-1",
        fill_time=datetime.now(timezone.utc),
        quantity=1.0,
        price=100.0,
    )
    service = OrderExecutionService(
        repository=_ApplyRepository(existing_fill),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    # Avoid background flush task noise; this test validates in-memory prediction path.
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]

    order = OrderRecord(id=202, symbol="MNQ", status=OrderStatus.SUBMITTED, quantity=1.0)
    update = TradeUpdate(
        ib_order_id="202",
        status="Filled",
        filled=1.0,
        remaining=0.0,
        message={
            "fill": {
                "execution": {
                    "execId": "exec-1",
                    "time": "20260210 12:00:00",
                    "shares": 1,
                    "price": 100.0,
                    "symbol": "MNQ",
                }
            }
        },
    )

    updated = await service._apply_trade_update(order, update)

    assert updated.status == OrderStatus.SUBMITTED
    assert updated.filled_quantity in (None, 0.0)


@pytest.mark.asyncio
async def test_apply_trade_update_ignores_new_exec_for_stale_terminal_order() -> None:
    existing_fill = OrderFillRecord(
        order_id=999,
        exec_id="other-exec",
        fill_time=datetime.now(timezone.utc),
        quantity=1.0,
        price=100.0,
    )
    service = OrderExecutionService(
        repository=_TerminalGuardRepository(existing_fill),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    service._ensure_flush_task = lambda: None  # type: ignore[method-assign]

    order = OrderRecord(
        id=303,
        symbol="MNQ",
        status=OrderStatus.FILLED,
        quantity=1.0,
        filled_quantity=1.0,
        executed_at=datetime.now(timezone.utc) - timedelta(minutes=10),
        updated_at=datetime.now(timezone.utc) - timedelta(minutes=10),
    )
    update = TradeUpdate(
        ib_order_id="303",
        status="Filled",
        filled=1.0,
        remaining=0.0,
        message={
            "fill": {
                "execution": {
                    "execId": "new-exec-for-other-order",
                    "time": "20260217 07:00:00",
                    "shares": 1,
                    "price": 101.0,
                    "symbol": "MNQ",
                }
            }
        },
    )

    updated = await service._apply_trade_update(order, update)

    assert updated.status == OrderStatus.FILLED
    assert updated.filled_quantity == 1.0


def test_contextual_match_window_is_capped_to_hours() -> None:
    service = OrderExecutionService(
        repository=_EmptyRepository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    service._contextual_match_window = timedelta(days=2)  # type: ignore[attr-defined]
    context = service._extract_trade_match_context(
        TradeUpdate(
            ib_order_id=None,
            message={"contract": {"symbol": "MNQ"}},
            event_time=datetime.now(timezone.utc),
        )
    )
    assert context is not None

    windows = service._contextual_match_windows(context)

    assert windows
    assert max(windows) <= timedelta(hours=2)


def test_extract_execution_identifiers_only_uses_exec_id() -> None:
    service = OrderExecutionService(
        repository=_EmptyRepository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    update = TradeUpdate(
        ib_order_id="29",
        message={
            "execId": "top-exec",
            "execution": {"execId": "exec-1", "permId": "749055353", "order_identifier": "29"},
            "fill": {
                "execution": {"execId": "exec-2", "permId": "749055353", "order_identifier": "29"},
                "commissionReport": {"execId": "exec-2", "permId": "749055353"},
            },
            "status": {"permId": "749055353", "order_identifier": "29"},
            "commissionReport": {"permId": "749055353"},
        },
    )

    identifiers = service._extract_execution_identifiers(update)

    assert identifiers == ("top-exec", "exec-1", "exec-2")
