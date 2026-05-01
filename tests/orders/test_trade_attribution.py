from __future__ import annotations

import logging
from datetime import datetime, timezone

import pytest

from src.common.trade_attribution import FilledOrderSnapshot, build_close_order_attributions
from src.common.orders import OrderSide
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, OrderStatus
from src.orders.service import OrderExecutionService


def _dt(hour: int, minute: int) -> datetime:
    return datetime(2026, 4, 24, hour, minute, tzinfo=timezone.utc)


def test_short_close_order_is_linked_to_latest_short_entry() -> None:
    records = [
        FilledOrderSnapshot(
            order_id=5350,
            symbol="MNQ",
            account="DU1",
            side="SELL",
            quantity=1.0,
            executed_at=_dt(1, 33),
            realized_pnl=None,
            strategy_id="18",
            strategy_name="Short18",
        ),
        FilledOrderSnapshot(
            order_id=5353,
            symbol="MNQ",
            account="DU1",
            side="BUY",
            quantity=1.0,
            executed_at=_dt(1, 38),
            realized_pnl=-25.74,
        ),
    ]

    result = build_close_order_attributions(records)

    attribution = result["5353"]
    assert attribution.position_side == "Short"
    assert attribution.opened_at == _dt(1, 33)
    assert attribution.strategy_ids == ["18"]
    assert attribution.strategy_names == ["Short18"]
    assert len(attribution.entry_links) == 1
    assert attribution.entry_links[0].order_id == "5350"
    assert attribution.entry_links[0].quantity == 1.0


def test_multi_strategy_close_order_keeps_all_opening_links() -> None:
    records = [
        FilledOrderSnapshot(
            order_id=1,
            symbol="MES",
            account="DU1",
            side="BUY",
            quantity=1.0,
            executed_at=_dt(9, 30),
            realized_pnl=None,
            strategy_id="1",
            strategy_name="Dom1",
        ),
        FilledOrderSnapshot(
            order_id=2,
            symbol="MES",
            account="DU1",
            side="BUY",
            quantity=1.0,
            executed_at=_dt(9, 31),
            realized_pnl=None,
            strategy_id="2",
            strategy_name="Dom2",
        ),
        FilledOrderSnapshot(
            order_id=3,
            symbol="MES",
            account="DU1",
            side="SELL",
            quantity=2.0,
            executed_at=_dt(9, 32),
            realized_pnl=90.0,
        ),
    ]

    result = build_close_order_attributions(records)

    attribution = result["3"]
    assert attribution.position_side == "Long"
    assert attribution.opened_at == _dt(9, 30)
    assert attribution.strategy_ids == ["1", "2"]
    assert attribution.strategy_names == ["Dom1", "Dom2"]
    assert [link.order_id for link in attribution.entry_links] == ["1", "2"]
    assert [link.quantity for link in attribution.entry_links] == [1.0, 1.0]


def test_close_order_can_match_accountless_entry_lot() -> None:
    records = [
        FilledOrderSnapshot(
            order_id=5350,
            symbol="MNQ",
            account=None,
            side="SELL",
            quantity=1.0,
            executed_at=_dt(1, 33),
            realized_pnl=None,
            strategy_id="18",
            strategy_name="Short18",
        ),
        FilledOrderSnapshot(
            order_id=5353,
            symbol="MNQ",
            account="DU9956252",
            side="BUY",
            quantity=1.0,
            executed_at=_dt(1, 38),
            realized_pnl=-25.74,
        ),
    ]

    result = build_close_order_attributions(records)

    attribution = result["5353"]
    assert attribution.position_side == "Short"
    assert attribution.opened_at == _dt(1, 33)
    assert attribution.strategy_ids == ["18"]
    assert [link.order_id for link in attribution.entry_links] == ["5350"]


def test_entry_lot_with_zero_realized_pnl_still_opens_position() -> None:
    records = [
        FilledOrderSnapshot(
            order_id=1,
            symbol="MNQ",
            account="DU1",
            side="SELL",
            quantity=1.0,
            executed_at=_dt(10, 0),
            realized_pnl=0.0,
            strategy_id="18",
            strategy_name="Trend",
        ),
        FilledOrderSnapshot(
            order_id=2,
            symbol="MNQ",
            account="DU1",
            side="BUY",
            quantity=1.0,
            executed_at=_dt(10, 5),
            realized_pnl=25.0,
        ),
    ]

    result = build_close_order_attributions(records)

    attribution = result["2"]
    assert attribution.position_side == "Short"
    assert attribution.opened_at == _dt(10, 0)
    assert attribution.strategy_ids == ["18"]
    assert attribution.strategy_names == ["Trend"]
    assert [link.order_id for link in attribution.entry_links] == ["1"]


def test_reversing_fill_closes_existing_lot_and_opens_new_residual_lot() -> None:
    records = [
        FilledOrderSnapshot(
            order_id=10,
            symbol="MES",
            account="DU1",
            side="BUY",
            quantity=1.0,
            executed_at=_dt(11, 0),
            realized_pnl=0.0,
            strategy_id="1",
            strategy_name="Long1",
        ),
        FilledOrderSnapshot(
            order_id=11,
            symbol="MES",
            account="DU1",
            side="SELL",
            quantity=2.0,
            executed_at=_dt(11, 5),
            realized_pnl=40.0,
            strategy_id="2",
            strategy_name="Short2",
        ),
        FilledOrderSnapshot(
            order_id=12,
            symbol="MES",
            account="DU1",
            side="BUY",
            quantity=1.0,
            executed_at=_dt(11, 10),
            realized_pnl=15.0,
        ),
    ]

    result = build_close_order_attributions(records)

    first_close = result["11"]
    assert first_close.position_side == "Long"
    assert [link.order_id for link in first_close.entry_links] == ["10"]

    second_close = result["12"]
    assert second_close.position_side == "Short"
    assert [link.order_id for link in second_close.entry_links] == ["11"]


class _DummyRepository:
    pass


def _service() -> OrderExecutionService:
    return OrderExecutionService(
        repository=_DummyRepository(),
        settings=OrdersServiceSettings(),
    )


@pytest.mark.asyncio
async def test_refresh_trade_attribution_runs_for_filled_order_without_realized_pnl(monkeypatch) -> None:
    service = _service()
    order = OrderRecord(
        id=99,
        symbol="MNQ",
        side=OrderSide.SELL,
        status=OrderStatus.FILLED,
        pnl=12.5,
    )
    called = False

    async def fake_refresh(target: OrderRecord) -> None:
        nonlocal called
        called = True
        assert target is order

    monkeypatch.setattr(service, "_refresh_trade_attribution_for_order", fake_refresh)

    await service._refresh_trade_attribution_if_needed(order)

    assert called is True


def test_missing_trade_attribution_logs_audit_friendly_warning(caplog) -> None:
    service = _service()
    order = OrderRecord(
        id=101,
        symbol="MNQ",
        side=OrderSide.SELL,
        status=OrderStatus.FILLED,
        account="DU1",
        raw_payload={"metadata": {"execution_kind": "exit"}},
    )

    with caplog.at_level(logging.WARNING):
        service._log_missing_trade_attribution(order, [order], executed_to=_dt(12, 0))

    record = next(
        item
        for item in caplog.records
        if getattr(item, "event", "") == "orders.trade_attribution.missing_open_order"
    )
    assert record.reason == "no_prior_filled_orders_before_close"
    assert record.order_id == 101
