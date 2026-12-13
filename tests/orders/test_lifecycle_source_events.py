import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from types import SimpleNamespace as N

import pytest

from src.orders.service import OrderExecutionService
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderStatus, OrderType
from ati_shared_sdk.common.trade_update import TradeUpdate
from tests.orders.test_spec_exit_admission import make_database, repository
from tests.orders.test_status_event_dedupe import _build_record
from tests.orders.test_options_journal_push import until


@pytest.mark.asyncio
async def test_missing_acknowledgement_deadline_keeps_order_and_waits_for_events():
    order = _build_record()
    order.sec_type = "STK"
    order.created_at = datetime.now(timezone.utc)
    repo = N(list_open_orders=AsyncMock(return_value=[order]),deactivate_unidentified=AsyncMock(return_value=order))
    service = OrderExecutionService(repo,OrdersServiceSettings())
    service._zombie_age_threshold = .03
    task = asyncio.create_task(service._monitor_zombie_orders())
    try:
        await until(lambda: order.id in service._lifecycle_events.fired)
        await asyncio.sleep(.05)
        assert repo.list_open_orders.await_count == 2
        assert not service._lifecycle_events.timers
        service._lifecycle_events.notify(order.id)  # A real later write is another opportunity.
        await until(lambda: repo.list_open_orders.await_count == 3)
        await asyncio.sleep(.05)
        assert repo.list_open_orders.await_count == 3
        repo.deactivate_unidentified.assert_not_awaited()
        assert order.status == OrderStatus.SUBMITTED
    finally:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)


@pytest.mark.asyncio
async def test_identifier_wait_reads_only_after_an_actual_committed_or_native_change():
    order = _build_record()
    repo = N(get_by_id=AsyncMock(return_value=order))
    service = OrderExecutionService(repo,OrdersServiceSettings())
    task = asyncio.create_task(service._await_broker_identifier(order,timeout=.5))
    await until(lambda: repo.get_by_id.await_count == 1)
    await asyncio.sleep(.15)
    assert repo.get_by_id.await_count == 1
    service._lifecycle_events.notify(order.id+1)
    await asyncio.sleep(.02)
    assert repo.get_by_id.await_count == 1
    order.adapter_order_id = 'native-id'
    service._lifecycle_events.notify(order.id)
    assert (await task).adapter_order_id == 'native-id'
    assert repo.get_by_id.await_count == 2


@pytest.mark.asyncio
async def test_identifier_timeout_does_not_issue_a_final_probe():
    order = _build_record()
    repo = N(get_by_id=AsyncMock(return_value=order))
    service = OrderExecutionService(repo,OrdersServiceSettings())
    assert await service._await_broker_identifier(order,timeout=.04) is order
    repo.get_by_id.assert_awaited_once()


@pytest.mark.asyncio
async def test_unmatched_update_waits_for_a_record_change_instead_of_timed_retry():
    service = OrderExecutionService(object(),OrdersServiceSettings())
    order = _build_record()
    service._locate_order = AsyncMock(side_effect=[None,order])
    service._apply_trade_update = AsyncMock()
    task = asyncio.create_task(service._retry_unmatched_update(N(),10,.01,'native-update'))
    try:
        await until(lambda: service._locate_order.await_count == 1)
        await asyncio.sleep(.05)
        assert service._locate_order.await_count == 1
        service._lifecycle_events.notify(order.id)
        await task
        assert service._locate_order.await_count == 2
        service._apply_trade_update.assert_awaited_once()
    finally:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)


@pytest.mark.asyncio
async def test_future_missing_native_receipt_remains_open_across_orphan_recovery_and_cancel():
    from src.orders.service import OrderExecutionError

    order = _build_record()
    order.sec_type = "FUT"
    order.status = OrderStatus.SUBMITTED
    order.created_at = datetime.now(timezone.utc) - timedelta(hours=1)
    repo = N(list_open_orders=AsyncMock(return_value=[order]), deactivate_unidentified=AsyncMock(),
             get_by_id=AsyncMock(return_value=order), update_fields=AsyncMock())
    broker = N(request_open_orders=AsyncMock(return_value=[]), cancel_order=AsyncMock())
    service = OrderExecutionService(repo, OrdersServiceSettings(), ib_client_factory=lambda: broker)

    await service._lifecycle_events.process()
    repo.deactivate_unidentified.assert_not_awaited()
    with pytest.raises(OrderExecutionError, match="future_order_outcome_unconfirmed"):
        await service._cancel_record(order, wait_for_identifier=False)
    broker.cancel_order.assert_not_awaited()
    repo.update_fields.assert_not_awaited()


def managed_stop_snapshot():
    stop = replace(_build_record(), account="DU123", contract_fingerprint="conid:123",
                   order_type=OrderType.STOP, status=OrderStatus.PRESUBMITTED,
                   client_order_id="stp-owned", adapter_order_ref="321",
                   created_at=datetime.now(timezone.utc) - timedelta(hours=1),
                   remaining_quantity=0, raw_payload={"metadata": {"managed_broker_stop": True}})
    snapshot = TradeUpdate(adapter_id="ibkr_paper", adapter_order_id="42", adapter_order_ref="321",
                           client_order_id="stp-owned", status="PreSubmitted", filled=0, remaining=1,
                           event_time=datetime.now(timezone.utc), message={
        "source": "orderStatusEvent",
        "order": {"orderId": 42, "permId": 321, "orderRef": "stp-owned", "account": "DU123",
                  "orderType": "STP", "action": "BUY"},
        "contract": {"secType": "FUT", "conId": 123},
    })
    return stop, snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize("has_permanent_id", [True, False])
async def test_open_managed_stop_keeps_its_session_id_when_late_callback_matches_another_order(has_permanent_id):
    stop, snapshot = managed_stop_snapshot()
    stop.adapter_order_id = "42"
    if not has_permanent_id:
        snapshot.adapter_order_ref = None
        snapshot.message["order"].pop("permId")
    repo = N(get_by_adapter_order_id=AsyncMock(return_value=stop),
             get_by_adapter_order_ref=AsyncMock(return_value=stop), update_fields=AsyncMock())
    service = OrderExecutionService(repo, OrdersServiceSettings())
    service._match_order_by_context = AsyncMock(return_value=replace(stop, id=102, order_type=OrderType.MARKET))

    assert await service._locate_order(snapshot) is stop
    repo.update_fields.assert_not_awaited()
    service._match_order_by_context.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", [None, "wrong_reference", "persisted_fill", "stop_already_filled"])
async def test_managed_stop_reclaims_wrongly_bound_id_before_cancelling(tmp_path, conflict):
    from src.orders.service import OrderExecutionError

    repo = repository(make_database(tmp_path, native_fills=True))
    stop, snapshot = managed_stop_snapshot()
    rejected = await repo.create(replace(
        stop, id=None, order_type=OrderType.MARKET, status=OrderStatus.REJECTED,
        rejection_reason="close_quantity_already_filled_or_reserved", raw_payload={},
        client_order_id="rejected-close", adapter_order_id="42", adapter_order_ref=None,
    ))
    stop = await repo.create(replace(stop, id=None))
    completed = replace(snapshot, status="Cancelled", remaining=0)
    broker = N(request_open_orders=AsyncMock(), cancel_order=AsyncMock(), request_completed_orders=AsyncMock(),
               retained_trade_callbacks_for_client=AsyncMock(side_effect=[[snapshot], [completed]]))
    service = OrderExecutionService(repo, OrdersServiceSettings(), ib_client_factory=lambda: broker,
                                    guarded_runner_client=broker)

    if conflict == "wrong_reference":
        snapshot.message["order"]["orderRef"] = "other-stop"
    elif conflict == "persisted_fill":
        await repo.execute("INSERT INTO order_fills (order_id, quantity) VALUES (?, 1)", (rejected.id,))
    elif conflict == "stop_already_filled":
        await repo.update_fields(stop.id, {"status": OrderStatus.FILLED})
        assert not await repo.restore_managed_stop_order_id(stop, rejected, "42")

    if conflict is None:
        result = await service.cancel_order(stop.id, wait_for_identifier=False)
        broker.cancel_order.assert_awaited_once_with("42")
        assert result.status is OrderStatus.CANCELLED
        assert result.adapter_order_id == result.broker_order_id == "42"
    elif conflict != "stop_already_filled":
        with pytest.raises(OrderExecutionError, match="future_order_outcome_unconfirmed"):
            await service.cancel_order(stop.id, wait_for_identifier=False)

    rejected = await repo.get_by_id(rejected.id)
    broker.request_open_orders.assert_not_awaited()
    broker.request_completed_orders.assert_not_awaited()
    assert rejected.status is OrderStatus.REJECTED
    if conflict is None:
        assert rejected.adapter_order_id is None and rejected.broker_order_id is None
    else:
        broker.cancel_order.assert_not_awaited()
        assert rejected.adapter_order_id == rejected.broker_order_id == "42"
