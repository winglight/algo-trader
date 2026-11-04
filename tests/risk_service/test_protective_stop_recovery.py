import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from ati_shared_sdk.common.risk.engine import PositionRiskContext
from ati_shared_sdk.common.strategy_orders_api import (
    AsyncOrdersClient, OrdersClientResponseError, OrdersClientUnavailable,
)
from src.risk_service.service import RiskService
from src.risk_service.state import PositionState


OPENED = datetime(2026, 11, 4, 0, 25, 9, tzinfo=timezone.utc)


def fixture():
    service = RiskService.__new__(RiskService)
    service._exit_position_epsilon = 1e-9
    service._spec_position_cache = {}
    service._spec_position_cache_ttl = timedelta(minutes=1)
    service._protective_stops = {}
    service._spec_ee_state_store = None
    service._account_client = None
    service._append_exit_log = Mock()
    service._adopt_native_future_stop = AsyncMock(return_value=None)
    service._state_store = SimpleNamespace(get_position=AsyncMock(return_value=PositionState(
        symbol='QQQ', quantity=-1, avg_cost=28182.75, sec_type='STK',
        local_symbol='MNQZ6', contract_id=123)))
    context = PositionRiskContext(symbol='QQQ', quantity=-1, avg_cost=28182.75,
        contract_id=123, local_symbol='MNQZ6', position_opened_at=OPENED)
    record = SimpleNamespace(metadata={'deploymentId': 6}, strategy_id='strategy6',
        workflow_id='wf', spec_hash='hash')
    service._orders_client = SimpleNamespace(
        submit_order=AsyncMock(return_value={'id': 653, 'status': 'Submitted', 'quantity': 1}),
        modify_stop_order=AsyncMock(),
        get_order=AsyncMock(return_value={
            'id': 653, 'status': 'Submitted', 'filled_quantity': 0, 'scopeVerified': 'spec-exit.v1'}),
        list_orders=AsyncMock())
    return service, record, context


async def quote(service, record, context, price=28309.5):
    await service._handle_spec_stop_decision(record=record, context=context,
        decision={'action': {'type': 'PLACE_STOP', 'targetPrice': price}}, decision_trace_id='recovery')


@pytest.mark.asyncio
async def test_immediate_rejection_backs_off_across_quote_storm_and_retries_later():
    service, record, context = fixture()
    service._orders_client.submit_order.return_value = {'id': 632, 'status': 'Rejected'}
    for _ in range(100):
        await quote(service, record, context)
    service._orders_client.submit_order.assert_awaited_once()
    assert not service._protective_stops
    key = service._protective_stop_key(record=record, context=context)
    recovery = service._protective_stop_recovery[key]
    assert recovery.failures == 1
    recovery.retry_after = datetime.now(timezone.utc) - timedelta(seconds=1)
    await quote(service, record, context)
    assert service._orders_client.submit_order.await_count == 2
    assert recovery.failures == 2
    assert (recovery.retry_after - datetime.now(timezone.utc)).total_seconds() > 55


@pytest.mark.asyncio
async def test_delayed_rejection_is_read_before_modify_and_never_remains_active():
    service, record, context = fixture()
    await quote(service, record, context)
    service._orders_client.get_order.return_value = {
        'id': 653, 'status': 'Rejected', 'scopeVerified': 'spec-exit.v1'}
    for _ in range(100):
        await quote(service, record, context, price=28200)
    service._orders_client.modify_stop_order.assert_not_awaited()
    service._orders_client.submit_order.assert_awaited_once()
    service._orders_client.get_order.assert_awaited_once()
    assert not service._protective_stops


@pytest.mark.asyncio
async def test_terminal_modify_error_reconciles_once_instead_of_retrying_each_quote():
    service, record, context = fixture()
    await quote(service, record, context)
    tracked = next(iter(service._protective_stops.values()))
    tracked.updated_at -= timedelta(minutes=1)
    service._orders_client.modify_stop_order.side_effect = OrdersClientResponseError(400, 'cannot modify terminal order')
    service._orders_client.get_order.side_effect = [
        {'id': 653, 'status': 'Submitted', 'scopeVerified': 'spec-exit.v1'},
        {'id': 653, 'status': 'Rejected', 'scopeVerified': 'spec-exit.v1'},
    ]
    for _ in range(100):
        await quote(service, record, context, price=28200)
    service._orders_client.modify_stop_order.assert_awaited_once()
    assert not service._protective_stops


@pytest.mark.asyncio
async def test_unknown_submission_recovers_original_command_without_a_second_submit():
    service, record, context = fixture()
    service._orders_client.submit_order.side_effect = OrdersClientUnavailable('response lost')
    await quote(service, record, context)
    submission = service._orders_client.submit_order.call_args.args[0]
    key = service._protective_stop_key(record=record, context=context)
    service._protective_stop_recovery[key].retry_after = datetime.now(timezone.utc) - timedelta(seconds=1)
    service._orders_client.list_orders.return_value = {'items': [{'id': 653}]}
    await quote(service, record, context)
    service._orders_client.submit_order.assert_awaited_once()
    assert service._orders_client.list_orders.call_args.args[0]['command_id'] == submission.command_id
    assert service._protective_stops[key].order_id == 653


@pytest.mark.asyncio
@pytest.mark.parametrize('status', ['Filled', 'Cancelled', 'ApiCancelled', 'Inactive'])
async def test_terminal_native_state_is_never_modified(status):
    service, record, context = fixture()
    await quote(service, record, context)
    service._orders_client.get_order.return_value = {
        'id': 653, 'status': status, 'scopeVerified': 'spec-exit.v1'}
    await quote(service, record, context, price=28200)
    service._orders_client.modify_stop_order.assert_not_awaited()
    assert not service._protective_stops


@pytest.mark.asyncio
async def test_concurrent_quotes_create_only_one_stop():
    service, record, context = fixture()
    async def slow_submit(submission):
        await asyncio.sleep(0)
        return {'id': 653, 'status': 'Submitted', 'quantity': 1}
    service._orders_client.submit_order.side_effect = slow_submit
    await asyncio.gather(*(quote(service, record, context) for _ in range(20)))
    service._orders_client.submit_order.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('status', ['PendingCancel', 'Unknown', 'Submitted'])
async def test_unavailable_or_uncertain_state_never_creates_replacement_orders(status):
    service, record, context = fixture()
    await quote(service, record, context)
    service._orders_client.get_order.return_value = {'id': 653, 'status': status, 'filled_quantity': 0.5}
    for _ in range(20):
        await quote(service, record, context, price=28200)
    service._orders_client.submit_order.assert_awaited_once()
    service._orders_client.modify_stop_order.assert_not_awaited()
    assert service._protective_stops


@pytest.mark.asyncio
async def test_detail_outage_keeps_original_identity_and_bounds_reads():
    service, record, context = fixture()
    await quote(service, record, context)
    service._orders_client.get_order.side_effect = OrdersClientUnavailable('unavailable')
    for _ in range(20):
        await quote(service, record, context, price=28200)
    service._orders_client.get_order.assert_awaited_once()
    service._orders_client.modify_stop_order.assert_not_awaited()
    service._orders_client.submit_order.assert_awaited_once()
    assert next(iter(service._protective_stops.values())).order_id == 653


@pytest.mark.asyncio
async def test_native_adoption_uses_actual_orders_client_contract():
    service, record, context = fixture()
    context.account = 'native-account'
    context.symbol = 'MNQ'
    child = {'id': 631, 'source': 'native_future_protection', 'sec_type': 'FUT',
        'metrics_owner_id': 'spec-deployment:6', 'contract_fingerprint': 'conid:123',
        'side': 'BUY', 'quantity': 1, 'adapter_order_id': '180916',
        'parent_order_id': '630', 'stop_price': 28290.75, 'order_type': 'STP',
        'position_effect': 'CLOSE'}
    def respond(request):
        if request.url.path == '/healthz':
            return httpx.Response(200, json={'status': 'ok'})
        if request.url.path == '/orders':
            return httpx.Response(200, json={'items': [{'id': 631, 'order_type': 'STP', 'side': 'BUY'}]})
        assert request.headers.get('X-Spec-Exit-Scope')
        value = child if request.url.path.endswith('/631') else {
            'id': 630, 'metrics_owner_id': 'spec-deployment:6', 'executed_at': OPENED.isoformat()}
        return httpx.Response(200, json={'order': value, 'scopeVerified': 'spec-exit.v1'})
    client = AsyncOrdersClient('http://orders', transport=httpx.MockTransport(respond))
    service._orders_client = client
    try:
        adopted = await RiskService._adopt_native_future_stop(service, record, context, datetime.now(timezone.utc))
        assert adopted.order_id == 631 and adopted.stop_price == 28290.75
    finally:
        await client.aclose()
