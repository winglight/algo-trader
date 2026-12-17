from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.orders import OrderSide, OrderStatus, OrderType
from ati_shared_sdk.common.risk.engine import PositionRiskContext
from ati_shared_sdk.common.strategy_orders_api import OrdersClientResponseError
from src.orders.config import OrdersServiceSettings
from src.orders.managed_stop import observe, verify_terminal
from src.orders.models import OrderRecord
from src.orders.service import OrderExecutionService
from src.risk_service.config import RiskServiceSettings
from src.risk_service.position_protection import BROKER, MANUAL_RECORD, RISK, PositionProtection
from src.risk_service.service import RiskService


def setup(quantity):
    orders = SimpleNamespace(
        managed_stop_observation=AsyncMock(return_value={}),
        modify_stop_order=AsyncMock(), submit_order=AsyncMock(),
    )
    position = PositionRiskContext(
        "MNQ", quantity, 100, account="DU1", contract_id=11, local_symbol="MNQZ6",
        position_owner_id="MANUAL", position_lifecycle_id="opening-1",
        position_opened_at=datetime.now(timezone.utc),
        position_entry_links=({"order_id": "5", "quantity": str(abs(quantity))},),
    )
    store = SimpleNamespace(get_position=AsyncMock(return_value=SimpleNamespace(
        sec_type="FUT", currency="USD", exchange="CME", contract_id=11, local_symbol="MNQZ6",
        account="DU1", symbol="MNQ", quantity=quantity, updated_at=None,
    )))
    service = RiskService(RiskServiceSettings(), orders_client=orders, state_store=store)
    service._protective_position_is_current = AsyncMock(return_value=True)
    service._find_legacy_spec_stop = AsyncMock(return_value=None)
    service.publish_exit_summary_snapshot = AsyncMock()
    protection = service._position_protection
    protection.routing = AsyncMock(return_value=("ibkr_paper", BROKER))
    protection.levels = AsyncMock(return_value={})
    return service, orders, position


@pytest.mark.asyncio
@pytest.mark.parametrize("quantity,side,price", [(2, OrderSide.SELL, 95), (-2, OrderSide.BUY, 105)])
async def test_opening_lifecycle_places_broker_stp_without_a_quote(quantity, side, price):
    service, orders, position = setup(quantity)
    await service._position_protection.reconcile(MANUAL_RECORD, position, price)
    order = orders.submit_order.await_args.args[0]
    assert (order.order_type, order.side, order.stop_price, order.tif, order.quantity) == (
        OrderType.STOP, side, price, "GTC", abs(quantity),
    )
    assert order.raw_payload["metadata"]["strategy_position_scope"]["positionId"] == "opening-1"
    assert order.raw_payload["metadata"]["managed_broker_stop"] is True
    assert order.outside_rth is True


@pytest.mark.asyncio
async def test_move_uses_old_order_and_old_confirmation_until_broker_readback():
    service, orders, position = setup(-2)
    original = {"id": 51, "status": "Submitted", "quantity": 3, "filled_quantity": 1,
                "confirmed_stop_price": 105}
    orders.managed_stop_observation.side_effect = [original, original]
    protection = service._position_protection
    await protection.reconcile(MANUAL_RECORD, position, 104)
    assert orders.modify_stop_order.await_args.kwargs["id"] == 51
    assert orders.modify_stop_order.await_args.kwargs["stop_price"] == 104
    assert orders.modify_stop_order.await_args.kwargs["remaining_quantity"] == 2
    assert protection.confirmed(position) == 105
    orders.submit_order.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("quantity, desired", [(2, 94), (-2, 96)])
async def test_working_futures_stop_keeps_its_price_when_automatic_target_is_looser(quantity, desired):
    service, orders, position = setup(quantity)
    original = {"id": 51, "status": "Submitted", "quantity": 2, "filled_quantity": 0,
                "confirmed_stop_price": 95}
    orders.managed_stop_observation.return_value = original
    protection = service._position_protection

    await protection.reconcile(MANUAL_RECORD, position, desired)
    orders.modify_stop_order.assert_not_awaited()

    orders.managed_stop_observation.return_value = {**original, "quantity": 1}
    await protection.reconcile(MANUAL_RECORD, position, desired, force=True)
    args = orders.modify_stop_order.await_args.kwargs
    assert (args["id"], args["stop_price"], args["remaining_quantity"], args["manual_price"]) == (51, 95, 2, False)

    protection.levels.return_value = {"sl": desired}
    await protection.reconcile(MANUAL_RECORD, position, desired, force=True)
    args = orders.modify_stop_order.await_args.kwargs
    assert (args["id"], args["stop_price"], args["manual_price"]) == (51, desired, True)
    orders.submit_order.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('rejected', [False, True])
async def test_unchanged_stop_amendment_is_not_resent_while_awaiting_native_evidence(rejected):
    service, orders, position = setup(1)
    native = {'id': 51, 'status': 'PreSubmitted', 'quantity': 1, 'filled_quantity': 0,
              'confirmed_stop_price': 26440}
    orders.managed_stop_observation.return_value = native
    saved = {}

    async def set_value(key, value, *, get):
        assert get
        previous = saved.get(key)
        saved[key] = value
        return previous

    service._redis_manager = SimpleNamespace(get_client=AsyncMock(return_value=SimpleNamespace(set=set_value)))
    protection = service._position_protection

    if rejected:
        orders.modify_stop_order.side_effect = OrdersClientResponseError(400, 'ORDINARY_ORDER_IDENTITY_MISMATCH')
        with pytest.raises(OrdersClientResponseError):
            await protection.reconcile(MANUAL_RECORD, position, 26700.5)
        orders.modify_stop_order.side_effect = None
    else:
        await protection.reconcile(MANUAL_RECORD, position, 26700.5)

    restarted = PositionProtection(service)
    restarted.routing = protection.routing
    restarted.levels = protection.levels
    await restarted.reconcile(MANUAL_RECORD, position, 26700.5, force=True)
    orders.modify_stop_order.assert_awaited_once()

    await restarted.reconcile(MANUAL_RECORD, position, 26701, force=True)
    assert orders.modify_stop_order.await_count == 2
    assert orders.modify_stop_order.await_args.kwargs['stop_price'] == 26701

    orders.managed_stop_observation.return_value = {**native, 'confirmed_stop_price': 26701}
    await restarted.reconcile(MANUAL_RECORD, position, 26701, force=True)
    assert orders.modify_stop_order.await_count == 2
    assert restarted.confirmed(position) == 26701
    orders.submit_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_working_futures_stop_replaced_only_after_confirmed_cancellation():
    service, orders, position = setup(-2)
    original = {"id": 51, "status": "PreSubmitted", "quantity": 2, "filled_quantity": 0,
                "confirmed_stop_price": 105, "confirmed_outside_rth": False}
    retired = {**original, "status": "Cancelled"}
    upgraded = {**original, "id": 52, "confirmed_outside_rth": True, "requested_outside_rth": True}
    orders.managed_stop_observation.side_effect = [original, original, retired, upgraded, upgraded]
    service._cancel_tracked_exit_order = AsyncMock(side_effect=[False, True])
    service._cancel_tracked_take_profit_target = AsyncMock(return_value=True)
    protection = service._position_protection
    await protection.reconcile(MANUAL_RECORD, position, 105)
    orders.submit_order.assert_not_awaited()
    await protection.reconcile(MANUAL_RECORD, position, 105, force=True)
    await protection.reconcile(MANUAL_RECORD, position, 105, force=True)
    assert service._cancel_tracked_exit_order.await_count == 2
    orders.modify_stop_order.assert_not_awaited()
    orders.submit_order.assert_awaited_once()
    replacement = orders.submit_order.await_args.args[0]
    assert (replacement.stop_price, replacement.quantity, replacement.outside_rth) == (105, 2, True)
    assert replacement.raw_payload["metadata"]["outside_rth"] is True


@pytest.mark.asyncio
async def test_risk_mode_switch_only_clears_confirmed_terminal_stop():
    service, orders, position = setup(-2)
    protection = service._position_protection
    protection.routing.return_value = ("ibkr_paper", RISK)
    orders.managed_stop_observation.return_value = {"id": 51, "status": "Submitted", "quantity": 2,
                                                      "confirmed_stop_price": 105}
    service._cancel_tracked_exit_order = AsyncMock(side_effect=[False, True])
    await protection.reconcile(MANUAL_RECORD, position, 105)
    assert protection.confirmed(position) == 105
    await protection.reconcile(MANUAL_RECORD, position, 105, force=True)
    assert protection.confirmed(position) is None
    orders.submit_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_broker_mode_ignores_software_crossing_even_when_ack_is_pending():
    service, orders, position = setup(-2)
    protection = service._position_protection
    protection.levels.return_value = {"sl": 105, "tp": 95}
    service._position_evaluation_session = AsyncMock(return_value="RTH")
    service._handle_events = AsyncMock()
    service._protective_position_is_current.return_value = False
    assert await service.evaluate_position(replace(position, market_price=108), _spec_prepared=True) == ()
    await service.stop_live_position_orders()
    service._handle_events.assert_not_awaited()
    orders.modify_stop_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_same_rejected_stop_waits_before_submitting_again():
    service, orders, position = setup(-2)
    orders.managed_stop_observation.return_value = {
        "id": 51, "status": "Rejected", "quantity": 2, "requested_stop_price": 105,
        "rejected_at": datetime.now(timezone.utc).isoformat(),
    }
    protection = service._position_protection
    await protection.reconcile(MANUAL_RECORD, position, 105)
    orders.submit_order.assert_not_awaited()
    await protection.reconcile(MANUAL_RECORD, position, 106)
    orders.submit_order.assert_awaited_once()


@pytest.mark.asyncio
async def test_acknowledgement_requires_contract_and_account_match():
    order = OrderRecord(
        id=51, status=OrderStatus.SUBMITTED, adapter_id="ibkr_paper", adapter_order_id=89, adapter_order_ref="42",
        symbol="MNQ", account="DU1", side=OrderSide.BUY, contract_fingerprint="conid:11", metrics_owner_id="MANUAL",
        client_order_id="client-ref", quantity=2, filled_quantity=0, order_type=OrderType.STOP, stop_price=106.0,
        raw_payload={"metadata": {"managed_broker_stop": True, "strategy_position_scope": {"positionId": "opening-1"}}},
    )

    def update(account, contract, status):
        return SimpleNamespace(adapter_id="ibkr_paper", adapter_order_id=89, adapter_order_ref="42", status=status,
            client_order_id="client-ref", filled=0, message={"source": "orderStatusEvent", "order": {
                "orderRef": "client-ref", "account": account, "orderType": "STP", "action": "BUY",
                "auxPrice": 105.75, "totalQuantity": 2, "outsideRth": False}, "contract": {"conId": contract}})

    client = SimpleNamespace(retained_trade_callbacks_for_client=AsyncMock(return_value=[
        update("DU2", 11, "Submitted"), update("DU1", 12, "Submitted"), update("DU1", 11, "PendingSubmit"),
        update("DU2", 11, "Cancelled"),
    ]), request_open_orders=AsyncMock(), request_completed_orders=AsyncMock())
    repository = SimpleNamespace(list_close_admission_orders=AsyncMock(return_value=[order]), update_fields=AsyncMock())
    publisher = SimpleNamespace(publish=AsyncMock())
    service = OrderExecutionService(repository, OrdersServiceSettings(enable_status_events=True), publisher=publisher)
    service._ensure_ib_client = AsyncMock(return_value=client)
    service._guarded_runner_client = client
    scope = dict(symbol="MNQ", account="DU1", adapter_id="ibkr_paper", position_id="opening-1",
                 owner_id="MANUAL", contract_id=11)
    assert (await observe(service, **scope))["confirmed_stop_price"] is None
    repository.update_fields.assert_not_awaited()
    publisher.publish.assert_not_awaited()
    assert await verify_terminal(service, order) is None
    client.request_open_orders.assert_not_awaited()
    client.request_completed_orders.assert_not_awaited()

    # The amend request has already returned. The later native callback should
    # repair the retained price and update an already open orders page.
    confirmed_order = replace(order, stop_price=105.75)
    repository.update_fields.return_value = confirmed_order
    client.retained_trade_callbacks_for_client.return_value = [update("DU1", 11, "PreSubmitted")]
    observation = await observe(service, **scope)
    assert observation["confirmed_stop_price"] == 105.75
    assert observation["confirmed_outside_rth"] is False
    repository.update_fields.assert_awaited_once_with(51, {"stop_price": 105.75})

    publisher.publish.assert_awaited_once()
    channel, payload = publisher.publish.await_args.args
    assert channel == "orders.status"
    assert (payload["id"], payload["stop_price"], payload["status_changed"]) == (51, 105.75, False)
    repository.list_close_admission_orders.return_value = [confirmed_order]
    await observe(service, **scope)
    repository.update_fields.assert_awaited_once()
    publisher.publish.assert_awaited_once()

    # IBKR can advertise zero/zero counters while arming.
    order = replace(confirmed_order, status=OrderStatus.INACTIVE)
    rejected = replace(order, id=52, status=OrderStatus.REJECTED, adapter_order_id=None, adapter_order_ref=None)
    service._repository.list_close_admission_orders.return_value = [order, rejected]
    receipt = await observe(service, **scope)
    assert (receipt["id"], receipt["status"], receipt["confirmed_stop_price"]) == (51, "PreSubmitted", 105.75)
    client.retained_trade_callbacks_for_client.return_value = []
    assert (await observe(service, **scope))["status"] == "Unknown"
    client.retained_trade_callbacks_for_client.return_value = [update("DU1", 11, "Filled")]
    assert (await verify_terminal(service, order)).status == "Filled"


@pytest.mark.asyncio
async def test_working_native_stop_price_can_change_without_a_new_status_callback():
    order = OrderRecord(
        id=51, status=OrderStatus.PRESUBMITTED, adapter_id='ibkr_paper', adapter_order_id='89', adapter_order_ref='42',
        symbol='MNQ', sec_type='FUT', account='DU1', side=OrderSide.SELL, contract_fingerprint='conid:11',
        metrics_owner_id='MANUAL', client_order_id='stp-original', quantity=1, filled_quantity=0,
        order_type=OrderType.STOP, stop_price=26440,
        raw_payload={'metadata': {'managed_broker_stop': True, 'strategy_position_scope': {'positionId': 'opening-1'}}},
    )

    def update(source, price, permanent_id=42):
        return SimpleNamespace(
            adapter_id='ibkr_paper', adapter_order_id='89', adapter_order_ref=str(permanent_id), status='PreSubmitted',
            client_order_id='stp-original', filled=0, message={'source': source,
                'order': {'orderId': 89, 'permId': permanent_id, 'orderRef': 'stp-original', 'account': 'DU1',
                          'orderType': 'STP', 'action': 'SELL', 'auxPrice': price, 'totalQuantity': 1},
                'contract': {'conId': 11, 'secType': 'FUT'}},
        )

    runner = SimpleNamespace(retained_trade_callbacks_for_client=AsyncMock(return_value=[update('orderStatusEvent', 26440)]),
                             request_open_orders=AsyncMock(return_value=[update('callback_cache.open_orders', 27000, 43)]))
    repository = SimpleNamespace(list_close_admission_orders=AsyncMock(return_value=[order]), update_fields=AsyncMock())
    service = OrderExecutionService(repository, OrdersServiceSettings(), guarded_runner_client=runner)
    scope = dict(symbol='MNQ', account='DU1', adapter_id='ibkr_paper', position_id='opening-1',
                 owner_id='MANUAL', contract_id=11)
    assert (await observe(service, **scope))['confirmed_stop_price'] == 26440
    repository.update_fields.assert_not_awaited()

    runner.request_open_orders.return_value.append(update('callback_cache.open_orders', 26700.5))
    repository.update_fields.return_value = replace(order, stop_price=26700.5)
    assert (await observe(service, **scope))['confirmed_stop_price'] == 26700.5
    repository.update_fields.assert_awaited_once_with(51, {'stop_price': 26700.5})
