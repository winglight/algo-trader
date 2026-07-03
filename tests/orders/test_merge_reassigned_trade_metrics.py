from __future__ import annotations

from datetime import datetime, timezone

from src.orders.config import OrdersServiceSettings
from src.common.orders import OrderSide
from src.orders.models import OrderRecord, OrderStatus, PositionEffect
from src.orders.service import OrderExecutionService


class _DummyRepository:
    pass


def _order(**overrides):
    order = OrderRecord(symbol="MNQ")
    for key, value in overrides.items():
        setattr(order, key, value)
    return order


def test_merge_reassigned_trade_metrics_prefers_source_values():
    service = OrderExecutionService(
        repository=_DummyRepository(),
        settings=OrdersServiceSettings(),
    )

    now = datetime.now(timezone.utc)
    source = _order(
        filled_quantity=3.0,
        remaining_quantity=1.0,
        avg_fill_price=25010.5,
        fill_price=25011.0,
        executed_at=now,
        commission=4.25,
        realized_pnl=-15.0,
        unrealized_pnl=-5.5,
        pnl=-20.5,
    )
    source.updated_at = now

    target = _order(status=OrderStatus.FILLED)
    updates: dict[str, object] = {}

    service._merge_reassigned_trade_metrics(
        updates,
        source,
        include_metrics=True,
        target=target,
    )

    assert updates["filled_quantity"] == source.filled_quantity
    assert updates["remaining_quantity"] == source.remaining_quantity
    assert updates["avg_fill_price"] == source.avg_fill_price
    assert updates["commission"] == source.commission
    assert updates["realized_pnl"] == source.realized_pnl
    assert updates["unrealized_pnl"] == source.unrealized_pnl
    # total pnl should be composed from realized + unrealized components
    assert updates["pnl"] == source.realized_pnl + source.unrealized_pnl


def test_merge_reassigned_trade_metrics_does_not_copy_pnl_to_open_order():
    service = OrderExecutionService(
        repository=_DummyRepository(),
        settings=OrdersServiceSettings(),
    )

    source = _order(
        filled_quantity=1.0,
        remaining_quantity=0.0,
        avg_fill_price=29459.75,
        fill_price=29459.75,
        commission=1.24,
        realized_pnl=-432.14,
        unrealized_pnl=None,
        pnl=-432.14,
    )
    source.updated_at = datetime.now(timezone.utc)

    target = _order(
        status=OrderStatus.FILLED,
        side=OrderSide.BUY,
        position_effect=PositionEffect.OPEN,
        ib_open_close="O",
    )
    updates: dict[str, object] = {}

    service._merge_reassigned_trade_metrics(
        updates,
        source,
        include_metrics=True,
        target=target,
    )

    assert updates["commission"] == source.commission
    assert updates["avg_fill_price"] == source.avg_fill_price
    assert "realized_pnl" not in updates
    assert "unrealized_pnl" not in updates
    assert "pnl" not in updates


def test_fill_metric_updates_do_not_apply_pnl_to_open_order():
    service = OrderExecutionService(
        repository=_DummyRepository(),
        settings=OrdersServiceSettings(),
    )
    order = _order(
        status=OrderStatus.FILLED,
        side=OrderSide.BUY,
        quantity=1.0,
        position_effect=PositionEffect.OPEN,
        ib_open_close="O",
    )

    updates, _ = service._build_fill_metric_updates(
        order,
        {
            "filled_quantity": 1.0,
            "avg_price": 29459.75,
            "last_fill_price": 29459.75,
            "costs_total": 0.62,
            "realized_pnl": -432.14,
        },
        last_fill_time=None,
        allow_trade_metrics=True,
    )

    assert updates["commission"] == 0.62
    assert "realized_pnl" not in updates
    assert "pnl" not in updates
