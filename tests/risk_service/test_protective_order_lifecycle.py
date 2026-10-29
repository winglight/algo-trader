"""Protective orders must carry the same lifecycle boundary as market exits."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.risk_service.service import RiskService


OPENED = datetime(2026, 10, 26, 16, 5, 4, tzinfo=timezone.utc)
BUILDERS = ['_build_spec_stop_submission', '_build_spec_take_profit_submission']


def service_and_context(quantity=1, opened_at=OPENED):
    service = RiskService.__new__(RiskService)
    service._spec_position_cache = {}
    service._spec_position_cache_ttl = timedelta(minutes=1)
    context = SimpleNamespace(symbol='MNQ', account=None, quantity=quantity,
                              position_opened_at=opened_at, market_price=29468,
                              avg_cost=29465.305)
    return service, context


def build(service, context, builder):
    return getattr(service, builder)(
        record=SimpleNamespace(metadata={'deploymentId': 44}, strategy_id='strategy44',
                               workflow_id='workflow44', spec_hash='hash44'),
        context=context,
        decision={'source': {'ruleId': 'hard_stop.fixed_points'},
                  'action': {'type': 'PLACE_STOP', 'reason': 'initial_stop'}},
        decision_trace_id='bug407-fixture', target_price=29425.25,
    )


@pytest.mark.parametrize('builder', BUILDERS)
@pytest.mark.parametrize('quantity,side', [(1, 'LONG'), (-1, 'SHORT'), (4, 'LONG'), (-4, 'SHORT')])
def test_protective_builder_binds_current_episode(builder, quantity, side):
    service, context = service_and_context(quantity)
    submission = build(service, context, builder)
    metadata = submission.raw_payload['metadata']
    assert metadata['expected_position_opened_at'] == OPENED.isoformat()
    assert metadata['expected_position_side'] == side
    assert metadata['metrics_owner_id'] == 'spec-deployment:44'
    assert metadata['close_position'] and metadata['reduce_only']
    assert submission.quantity == abs(quantity)
    assert submission.quantity.is_integer()
    assert submission.side.value == ('SELL' if quantity > 0 else 'BUY')
    assert submission.position_effect == 'CLOSE'
    assert submission.as_payload()['raw_payload']['metadata'] == metadata


@pytest.mark.parametrize('builder', BUILDERS)
@pytest.mark.parametrize('opened_at', [None, '', 'invalid'])
def test_missing_episode_never_constructs_unscoped_protective_order(builder, opened_at):
    service, context = service_and_context(opened_at=opened_at)
    with pytest.raises(ValueError, match='protective_order_position_lifecycle_unavailable'):
        build(service, context, builder)


@pytest.mark.parametrize('builder', BUILDERS)
@pytest.mark.parametrize('quantity', [0, float('nan'), float('inf')])
def test_invalid_position_never_invents_a_side(builder, quantity):
    service, context = service_and_context(quantity)
    with pytest.raises(ValueError, match='protective_order_position_lifecycle_unavailable'):
        build(service, context, builder)


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['stop', 'take_profit'])
async def test_missing_episode_preserves_existing_protection(kind):
    from unittest.mock import AsyncMock, Mock
    from ati_shared_sdk.common.risk.engine import PositionRiskContext

    service, _ = service_and_context()
    context = PositionRiskContext(symbol='QQQ', quantity=100, avg_cost=100)
    service._exit_position_epsilon = 1e-9
    service._spec_take_profit_order_min_delta = 0.01
    service._spec_take_profit_order_min_interval_seconds = 0
    record = SimpleNamespace(metadata={'deploymentId': 44}, strategy_id='strategy44')
    key = service._protective_stop_key(record=record, context=context)
    existing = SimpleNamespace(stop_price=95, target_price=105,
                               updated_at=OPENED, submitted_at=OPENED, order_id=432)
    service._protective_stops = {key: existing}
    service._take_profit_targets = {key + ':tp': existing}
    service._state_store = SimpleNamespace(get_position=AsyncMock(
        return_value=SimpleNamespace(sec_type='STK')))
    service._orders_client = SimpleNamespace(submit_order=AsyncMock(),
                                             modify_stop_order=AsyncMock())
    service._cancel_tracked_take_profit_target = AsyncMock()
    service._append_exit_log = Mock()
    await getattr(service, '_handle_spec_' + kind + '_decision')(
        record=record, context=context,
        decision={'action': {'type': 'MOVE_STOP' if kind == 'stop' else 'MOVE_TAKE_PROFIT',
                             'targetPrice': 110}}, decision_trace_id='missing-episode')
    service._orders_client.submit_order.assert_not_called()
    service._orders_client.modify_stop_order.assert_not_called()
    service._cancel_tracked_take_profit_target.assert_not_called()
    assert service._protective_stops[key] is existing
    assert service._take_profit_targets[key + ':tp'] is existing
    assert service._append_exit_log.call_args.kwargs['event'] == 'exit.protective_order.blocked'


def test_cached_episode_is_frozen_before_cancellation_await():
    from ati_shared_sdk.common.risk.engine import PositionRiskContext
    service, _ = service_and_context()
    context = PositionRiskContext(symbol='QQQ', quantity=100, avg_cost=100)
    key = service._spec_position_cache_key(context.symbol, context.account)
    service._spec_position_cache[key] = SimpleNamespace(
        opened_at=OPENED, refreshed_at=datetime.now(timezone.utc))
    bound = service._bind_protective_order_position_context(context)
    service._spec_position_cache.clear()
    assert context.position_opened_at is None
    assert bound.position_opened_at == OPENED
    for builder in BUILDERS:
        assert build(service, bound, builder).raw_payload['metadata'][
            'expected_position_opened_at'] == OPENED.isoformat()


@pytest.mark.asyncio
async def test_future_stop_is_submitted_natively_and_recovered_without_losing_identity():
    from unittest.mock import AsyncMock, Mock
    from ati_shared_sdk.common.risk.engine import PositionRiskContext
    service,_=service_and_context()
    context=PositionRiskContext(symbol='MNQ',account='DU1',quantity=1,avg_cost=29465,
                                position_opened_at=OPENED,contract_id=123,local_symbol='MNQZ6')
    record=SimpleNamespace(metadata={'deploymentId':44},strategy_id='strategy44',workflow_id='wf',spec_hash='hash')
    service._exit_position_epsilon=1e-9;service._protective_stops={};service._append_exit_log=Mock()
    service._state_store=SimpleNamespace(get_position=AsyncMock(return_value=SimpleNamespace(sec_type='FUT')))
    submission=build(service,context,'_build_spec_stop_submission')
    service._build_spec_stop_submission=Mock(return_value=submission)
    service._orders_client=SimpleNamespace(submit_order=AsyncMock(return_value={'id':55,'status':'Submitted','quantity':1}),modify_stop_order=AsyncMock())
    service._spec_ee_state_store=SimpleNamespace(get_or_create=lambda **kw:SimpleNamespace(risk=SimpleNamespace(current_stop_price=29425.25)))
    await service._sync_tracked_virtual_stop_from_ee_state(record=record,context=context)
    service._orders_client.submit_order.assert_awaited_once()
    key=service._protective_stop_key(record=record,context=context)
    assert service._protective_stops[key].order_id==55
    await service._sync_tracked_virtual_stop_from_ee_state(record=record,context=context)
    service._orders_client.submit_order.assert_awaited_once()
    assert service._protective_stops[key].order_id==55


@pytest.mark.asyncio
async def test_attached_native_future_stop_is_adopted_without_sending_a_second_stop():
    from unittest.mock import AsyncMock, Mock
    from ati_shared_sdk.common.risk.engine import PositionRiskContext
    service, _ = service_and_context()
    context = PositionRiskContext(symbol='MNQ', account='DU1', quantity=1, avg_cost=29465,
        position_opened_at=OPENED, contract_id=123, local_symbol='MNQZ6')
    record = SimpleNamespace(metadata={'deploymentId':44}, strategy_id='strategy44', workflow_id='wf', spec_hash='hash')
    service._exit_position_epsilon = 1e-9
    service._protective_stops = {}
    service._append_exit_log = Mock()
    service._state_store = SimpleNamespace(get_position=AsyncMock(return_value=SimpleNamespace(sec_type='FUT')))
    child = {'id':901, 'source':'native_future_protection', 'sec_type':'FUT', 'account':'DU1',
        'metrics_owner_id':'spec-deployment:44', 'contract_fingerprint':'conid:123', 'side':'SELL',
        'quantity':1, 'adapter_order_id':'native-child', 'client_order_id':'fprot-test',
        'parent_order_id':'900', 'stop_price':29425.25, 'order_type':'STP', 'reduce_only':True}
    parent = {'account':'DU1', 'metrics_owner_id':'spec-deployment:44', 'executed_at':OPENED.isoformat()}
    service._orders_client = SimpleNamespace(list_orders=AsyncMock(return_value={'items':[child]}),
        get_order=AsyncMock(return_value=parent), submit_order=AsyncMock(), modify_stop_order=AsyncMock())
    service._spec_ee_state_store = SimpleNamespace(get_or_create=lambda **kw:SimpleNamespace(
        risk=SimpleNamespace(current_stop_price=29425.25)))
    await service._sync_tracked_virtual_stop_from_ee_state(record=record, context=context)
    key = service._protective_stop_key(record=record, context=context)
    assert service._protective_stops[key].order_id == 901
    service._orders_client.submit_order.assert_not_awaited()
    service._orders_client.modify_stop_order.assert_not_awaited()
    parent['executed_at'] = (OPENED - timedelta(days=1)).isoformat()
    assert await service._adopt_native_future_stop(record, context, datetime.now(timezone.utc)) is None
