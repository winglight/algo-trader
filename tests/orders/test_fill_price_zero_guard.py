from __future__ import annotations

from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord
from src.orders.service import OrderExecutionService


class _DummyRepository:
    pass


def _service() -> OrderExecutionService:
    return OrderExecutionService(
        repository=_DummyRepository(),
        settings=OrdersServiceSettings(),
    )


def test_build_fill_metric_updates_backfills_nonzero_price_over_zero() -> None:
    service = _service()
    order = OrderRecord(symbol="MES", avg_fill_price=0.0, fill_price=0.0, quantity=1.0)

    updates, _ = service._build_fill_metric_updates(
        order,
        {"filled_quantity": 1.0, "avg_price": 6898.25},
        last_fill_time=None,
        allow_trade_metrics=False,
    )

    assert updates["avg_fill_price"] == 6898.25
    assert updates["fill_price"] == 6898.25


def test_build_fill_metric_updates_refreshes_aggregate_and_last_fill_prices() -> None:
    service = _service()
    order = OrderRecord(symbol="MNQ", avg_fill_price=27148.5, fill_price=27148.5, quantity=4.0)

    updates, _ = service._build_fill_metric_updates(
        order,
        {
            "filled_quantity": 4.0,
            "avg_price": 27168.75,
            "last_fill_price": 27175.5,
        },
        last_fill_time=None,
        allow_trade_metrics=False,
    )

    assert updates["avg_fill_price"] == 27168.75
    assert updates["fill_price"] == 27175.5


def test_build_fill_metric_updates_does_not_overwrite_price_with_zero() -> None:
    service = _service()
    order = OrderRecord(symbol="MES", avg_fill_price=6898.25, fill_price=6898.25, quantity=1.0)

    updates, _ = service._build_fill_metric_updates(
        order,
        {"filled_quantity": 1.0, "avg_price": 0.0},
        last_fill_time=None,
        allow_trade_metrics=False,
    )

    assert "avg_fill_price" not in updates
    assert "fill_price" not in updates


def test_merge_buffered_updates_keeps_existing_nonzero_prices() -> None:
    service = _service()
    current = {"avg_fill_price": 6898.25, "fill_price": 6898.25}

    service._merge_buffered_updates(
        current,
        {"avg_fill_price": 0.0, "fill_price": 0.0},
    )

    assert current["avg_fill_price"] == 6898.25
    assert current["fill_price"] == 6898.25
