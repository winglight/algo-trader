from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.common.trade_update import TradeUpdate
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderFillRecord, OrderRecord, OrderStatus, PositionEffect
from src.orders.routes.orders import _record_list_payload, _record_payload
from src.orders.service import OrderExecutionService


@pytest.mark.asyncio
async def test_native_stock_early_flags_are_buffered_without_losing_prior_confirmation():
    order = OrderRecord(
        id=7, symbol="QQQ", adapter_id="ibkr_paper", adapter_order_id="7",
        side=OrderSide.BUY, status=OrderStatus.SUBMITTED, quantity=1,
        adapter_metadata={"schemaVersion": 1, "native": {"openClose": "O", "includeEarly": True}},
    )
    service = OrderExecutionService(repository=object(), settings=OrdersServiceSettings())
    service._buffer_order_update = AsyncMock()
    update = TradeUpdate(
        adapter_id="ibkr_paper", adapter_order_id="7", status="Submitted",
        event_time=datetime.now(UTC),
        adapter_metadata={"schemaVersion": 1, "native": {"conditionsIncludeEarly": False}},
    )

    await service._apply_trade_update(order, update)

    previous, changes, *_ = service._buffer_order_update.await_args.args
    assert previous.adapter_metadata["native"] == {"openClose": "O", "includeEarly": True}
    assert changes["adapter_metadata"]["native"] == {
        "openClose": "O", "includeEarly": True, "conditionsIncludeEarly": False,
    }
    for response in (_record_payload(order), _record_list_payload(order)):
        assert response["adapter_metadata"]["native"] == {
            "includeEarly": True, "conditionsIncludeEarly": False,
        }


@pytest.mark.asyncio
async def test_persisted_commission_callback_is_idempotent_after_restart():
    now = datetime.now(UTC)
    order = OrderRecord(
        id=7,
        symbol="QQQ",
        adapter_id="ibkr_paper",
        adapter_order_id="7",
        side=OrderSide.BUY,
        position_effect=PositionEffect.CLOSE,
        status=OrderStatus.FILLED,
        quantity=100,
        filled_quantity=100,
        remaining_quantity=0,
        commission=1.0003,
        realized_pnl=406.53,
        pnl=406.53,
    )
    fill = OrderFillRecord(
        order_id=7,
        adapter_id="ibkr_paper",
        adapter_execution_id="execution-one",
        quantity=100,
        price=709,
        commission=1.0003,
        realized_pnl=406.53,
        currency="USD",
        fill_time=now,
    )
    repository = AsyncMock()
    repository.get_fill_by_adapter_execution_id.return_value = fill
    repository.aggregate_fill_metrics.return_value = {
        "filled_quantity": 100,
        "avg_price": 709,
        "costs_total": 1.0003,
        "realized_pnl": 406.53,
        "last_fill_time": now,
    }
    update = TradeUpdate(
        adapter_id="ibkr_paper",
        adapter_order_id="7",
        status="Filled",
        event_time=now,
        commission=1.0003,
        realized_pnl=406.53,
        message={
            "commissionReport": {
                "execId": "execution-one",
                "commission": 1.0003,
                "realizedPNL": 406.53,
                "currency": "USD",
            }
        },
    )
    for _ in range(3):
        service = OrderExecutionService(
            repository=repository, settings=OrdersServiceSettings()
        )
        service._buffer_order_update = AsyncMock()
        service._persist_metric_snapshot = AsyncMock()
        service._recover_terminal_status_from_persisted_fills = AsyncMock(
            return_value=now
        )
        order = await service._apply_trade_update(order, update)
        assert (order.commission, order.realized_pnl, order.pnl) == pytest.approx(
            (1.0003, 406.53, 406.53)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("raise_failure", [False, True])
async def test_corrected_fee_failed_persist_and_retry_do_not_accumulate(partial, raise_failure):
    now = datetime.now(UTC)
    fill = OrderFillRecord(
        order_id=7,
        adapter_id="ibkr_paper",
        adapter_execution_id="one",
        quantity=40,
        price=104,
        commission=1,
        realized_pnl=159,
        currency="USD",
        fill_time=now,
    )
    order = OrderRecord(
        id=7,
        symbol="QQQ",
        adapter_id="ibkr_paper",
        adapter_order_id="7",
        side=OrderSide.SELL,
        position_effect=PositionEffect.CLOSE,
        status=OrderStatus.SUBMITTED if partial else OrderStatus.FILLED,
        quantity=100 if partial else 40,
        filled_quantity=40,
        remaining_quantity=60 if partial else 0,
        commission=1,
        realized_pnl=159,
        pnl=159,
    )

    class Repository:
        fail = True

        async def get_fill_by_adapter_execution_id(self, *args):
            return fill

        async def update_fill_fields(self, *args, **fields):
            if self.fail:
                if raise_failure:
                    raise RuntimeError("simulated storage failure")
                return None
            for k, v in fields.items():
                setattr(fill, k, v)
            return fill

        async def aggregate_fill_metrics(self, *args):
            return {
                "filled_quantity": 40,
                "costs_total": fill.commission,
                "realized_pnl": fill.realized_pnl,
            }

    repo = Repository()

    def service():
        s = OrderExecutionService(repository=repo, settings=OrdersServiceSettings())
        s._buffer_order_update = AsyncMock()
        s._persist_metric_snapshot = AsyncMock()
        s._recover_terminal_status_from_persisted_fills = AsyncMock(return_value=now)
        return s

    update = TradeUpdate(
        adapter_id="ibkr_paper",
        adapter_order_id="7",
        status="Submitted" if partial else "Filled",
        event_time=now,
        message={
            "commissionReport": {
                "execId": "one",
                "commission": 1.25,
                "realizedPNL": 158.75,
                "currency": "USD",
            }
        },
    )
    unchanged = await service()._apply_trade_update(order, update)
    assert unchanged.commission == 1 and unchanged.pnl == 159
    repo.fail = False
    corrected = await service()._apply_trade_update(unchanged, update)
    assert corrected.commission == 1.25 and corrected.pnl == 158.75
    replay = await service()._apply_trade_update(corrected, update)
    assert replay.commission == 1.25 and replay.pnl == 158.75


def test_persisted_aggregate_zero_is_authoritative_not_missing():
    service = OrderExecutionService(
        repository=object(), settings=OrdersServiceSettings()
    )
    order = OrderRecord(
        symbol="QQQ",
        position_effect=PositionEffect.CLOSE,
        status=OrderStatus.FILLED,
        quantity=100,
        commission=1,
        pnl=25,
        realized_pnl=25,
    )
    updates, _ = service._build_fill_metric_updates(
        order,
        {
            "costs_total": 0,
            "commission_authoritative_zero": True,
            "realized_pnl": 0,
            "realized_authoritative_zero": True,
        },
        last_fill_time=None,
        allow_trade_metrics=True,
    )
    assert (
        updates["commission"] == 0
        and updates["pnl"] == 0
        and updates["realized_pnl"] == 0
    )
    missing, _ = service._build_fill_metric_updates(
        order,
        {"costs_total": None, "realized_pnl": None},
        last_fill_time=None,
        allow_trade_metrics=True,
    )
    assert not any(k in missing for k in ["commission", "pnl", "realized_pnl"])


@pytest.mark.asyncio
async def test_distinct_fills_that_net_zero_are_proven_but_placeholder_zero_is_not():
    from src.orders.repository import OrderRepository

    repository = OrderRepository(session_factory=lambda: None)
    rows = [
        {
            "adapter_id": "test",
            "adapter_execution_id": str(i),
            "quantity": 40,
            "price": 100,
            "realized_pnl": value,
        }
        for i, value in enumerate([25, -25])
    ]
    repository.fetch_all = AsyncMock(return_value=rows)
    aggregate = await repository.aggregate_fill_metrics(7)
    assert aggregate["realized_pnl"] == 0
    assert aggregate["realized_authoritative_zero"] is True
    repository.fetch_all = AsyncMock(return_value=[{**rows[0], "realized_pnl": 0}])
    placeholder = await repository.aggregate_fill_metrics(7)
    assert placeholder["realized_pnl"] is None
    assert placeholder["realized_authoritative_zero"] is False


@pytest.mark.asyncio
async def test_commission_correction_buffer_flush_publishes_invalidation():
    now = datetime.now(UTC)
    record = OrderRecord(
        id=7,
        symbol="QQQ",
        adapter_id="test",
        adapter_order_id="7",
        position_effect=PositionEffect.CLOSE,
        status=OrderStatus.FILLED,
        quantity=100,
        filled_quantity=100,
        remaining_quantity=0,
        commission=1,
        realized_pnl=399,
        pnl=399,
    )

    class Repository:
        async def aggregate_fill_metrics(self, *args):
            return {"filled_quantity": 100, "costs_total": 2, "realized_pnl": 398}

        async def update_fields(self, order_id, fields):
            for k, v in fields.items():
                setattr(record, k, v)
            return record

        async def get_by_id(self, *args):
            return record

    publisher = AsyncMock()
    service = OrderExecutionService(
        repository=Repository(), settings=OrdersServiceSettings(), publisher=publisher
    )
    service._ensure_flush_task = lambda: None
    service._backfill_existing_fill_metrics_from_update = AsyncMock(
        return_value=(True, now)
    )
    service._persist_metric_snapshot = AsyncMock()
    service._refresh_trade_attribution_for_order = AsyncMock()
    service._publish_spec_daily_metrics = AsyncMock()
    service._publish_broker_rejection_alert = AsyncMock()
    update = TradeUpdate(
        adapter_id="test",
        adapter_order_id="7",
        status="Filled",
        event_time=now,
        message={
            "commissionReport": {"execId": "one", "commission": 2, "realizedPNL": 398}
        },
    )
    await service._apply_trade_update(record, update)
    await service._flush_order_updates()
    status = [
        call.args[1]
        for call in publisher.publish.await_args_list
        if call.args[0] == "orders.status"
    ]
    assert len(status) == 1 and status[0]["pnl_invalidated"] is True
    assert status[0]["commission"] == 2
    publisher.reset_mock()
    await service._apply_trade_update(record, update)
    await service._flush_order_updates()
    assert not publisher.publish.await_args_list
