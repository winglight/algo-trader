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
async def test_future_stop_price_already_in_evaluator_submits_once():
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
    await service._recover_native_future_stop_from_ee_state(record=record,context=context)
    key=service._protective_stop_key(record=record,context=context)
    assert service._protective_stops[key].order_id == 55
    await service._recover_native_future_stop_from_ee_state(record=record,context=context)
    service._orders_client.submit_order.assert_awaited_once_with(submission)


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
    await service._handle_spec_stop_decision(record=record, context=context,
        decision={'action': {'type': 'PLACE_STOP', 'targetPrice': 29425.25}}, decision_trace_id='legacy')
    key = service._protective_stop_key(record=record, context=context)
    assert service._protective_stops[key].order_id == 901
    service._orders_client.submit_order.assert_not_awaited()
    service._orders_client.modify_stop_order.assert_not_awaited()
    parent['executed_at'] = (OPENED - timedelta(days=1)).isoformat()
    assert await service._adopt_native_future_stop(record, context, datetime.now(timezone.utc)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("broker_order_id", ["501", None])
async def test_restart_recovers_scoped_post_fill_stop_without_second_submission(broker_order_id):
    from unittest.mock import AsyncMock, Mock
    from ati_shared_sdk.common.risk.engine import PositionRiskContext

    service, _ = service_and_context()
    service._append_exit_log = Mock()
    service._exit_position_epsilon = 1e-9
    service._protective_stops = {}
    service._spec_ee_state_store = None
    context = PositionRiskContext(symbol="MNQ", account="DU1", quantity=1, avg_cost=29465,
        position_opened_at=OPENED, contract_id=123, local_symbol="MNQZ6",
        position_owner_id="spec-deployment:44", position_lifecycle_id="mnq-44-current")
    record = SimpleNamespace(metadata={"deploymentId": 44}, strategy_id="strategy44",
                             workflow_id="wf", spec_hash="hash")
    order = {
        "id": 501, "sec_type": "FUT", "metrics_owner_id": "spec-deployment:44", "order_source": "risk",
        "adapter_order_id": broker_order_id, "status": "Submitted" if broker_order_id else "Unknown",
        "contract_fingerprint": "conid:123", "side": "SELL", "order_type": "STP", "reduce_only": 1,
        "quantity": 1, "stop_price": 29425.25, "client_order_id": "risk-stop-original",
        "scopeVerified": "spec-exit.v1", "raw_payload": {"metadata": {
            "protective_stop": True, "expected_position_opened_at": OPENED.isoformat(),
            "strategy_position_scope": {"positionId": "mnq-44-current"},
        }},
    }
    service._orders_client = SimpleNamespace(
        list_orders=AsyncMock(return_value={"items": [{"id": 501, "side": "SELL", "order_type": "STP"}]}),
        get_order_for_spec_exit=AsyncMock(return_value=order),
        submit_order=AsyncMock(), modify_stop_order=AsyncMock(),
    )
    service._state_store = SimpleNamespace(get_position=AsyncMock(return_value=SimpleNamespace(sec_type="FUT")))
    await service._handle_spec_stop_decision(record=record, context=context,
        decision={"action": {"type": "PLACE_STOP", "targetPrice": 29425.25}}, decision_trace_id="restart")
    state = service._protective_stops[service._protective_stop_key(record=record, context=context)]
    assert (state.order_id, state.client_order_id) == (501, "risk-stop-original")
    assert "Unknown" in service._orders_client.list_orders.call_args.args[0]["status"]
    service._orders_client.submit_order.assert_not_awaited()
    service._orders_client.modify_stop_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_stop_discovery_reads_verified_detail_from_compact_list():
    from unittest.mock import AsyncMock, Mock
    from ati_shared_sdk.common.risk.engine import PositionRiskContext
    service, _ = service_and_context()
    service._append_exit_log = Mock()
    context = PositionRiskContext(symbol='MNQ', account='DU1', quantity=1, avg_cost=29465,
        position_opened_at=OPENED, contract_id=123, local_symbol='MNQZ6')
    record = SimpleNamespace(metadata={'deploymentId':44}, strategy_id='strategy44', workflow_id='wf', spec_hash='hash')
    child = {'id':901, 'source':'native_future_protection', 'sec_type':'FUT',
        'metrics_owner_id':'spec-deployment:44', 'contract_fingerprint':'conid:123', 'side':'SELL',
        'quantity':1, 'adapter_order_id':'native-child', 'parent_order_id':'900',
        'stop_price':29425.25, 'order_type':'STP', 'reduce_only':False, 'position_effect':'CLOSE',
        'scopeVerified':'spec-exit.v1'}
    parent = {'id':900, 'metrics_owner_id':'spec-deployment:44', 'executed_at':OPENED.isoformat(),
              'scopeVerified':'spec-exit.v1'}
    client = SimpleNamespace(list_orders=AsyncMock(return_value={'items':[
        {'id':901, 'order_type':'STP', 'side':'SELL', 'status':'Submitted'}]}),
        get_order_for_spec_exit=AsyncMock(side_effect=[child, parent]))
    service._orders_client = client
    state = await service._adopt_native_future_stop(record, context, datetime.now(timezone.utc))
    assert state.order_id == 901
    assert client.get_order_for_spec_exit.await_count == 2
    for call in client.get_order_for_spec_exit.call_args_list:
        assert call.args[1]['expected_account'] == 'DU1'
        assert call.args[1]['expected_contract_id'] == 123


@pytest.mark.asyncio
@pytest.mark.parametrize('current_quantity', [0, -1, 2, None])
async def test_post_fill_quotes_do_not_recreate_protection_from_stale_position(current_quantity):
    from unittest.mock import AsyncMock, Mock
    from ati_shared_sdk.common.risk.engine import PositionRiskContext
    from src.risk_service.state import PositionState
    service, _ = service_and_context()
    context = PositionRiskContext(symbol='MNQ', account='DU1', quantity=1, avg_cost=29465,
        position_opened_at=OPENED, contract_id=123, local_symbol='MNQZ6')
    record = SimpleNamespace(metadata={'deploymentId':44}, strategy_id='strategy44', workflow_id='wf', spec_hash='hash')
    stale = PositionState(symbol='MNQ', account='DU1', quantity=1, avg_cost=29465,
                          sec_type='FUT', contract_id=123, local_symbol='MNQZ6')
    service._exit_position_epsilon = 1e-9
    service._protective_stops = {}
    service._append_exit_log = Mock()
    service._account_client = object()
    service._spec_ee_state_store = None
    service._state_store = SimpleNamespace(get_position=AsyncMock(return_value=stale))
    service._orders_client = SimpleNamespace(submit_order=AsyncMock())
    snapshot = None if current_quantity is None else (() if current_quantity == 0 else (
        PositionState(symbol='MNQ', account='DU1', quantity=current_quantity, avg_cost=29465,
                      sec_type='FUT', contract_id=123, local_symbol='MNQZ6'),))
    service.refresh_positions_from_account = AsyncMock(return_value=snapshot)
    for _ in range(3):
        await service._handle_spec_stop_decision(record=record, context=context,
            decision={'action':{'type':'PLACE_STOP','targetPrice':29425.25}}, decision_trace_id='post-fill')
    service._orders_client.submit_order.assert_not_awaited()
    assert not service._protective_stops
    # Fresh, nonzero Account evidence enables protection for a new opening.
    service.refresh_positions_from_account.return_value = (stale,)
    service._orders_client.submit_order.return_value = {'id':902, 'status':'Submitted', 'quantity':1}
    await service._handle_spec_stop_decision(record=record, context=context,
        decision={'action':{'type':'PLACE_STOP','targetPrice':29425.25}}, decision_trace_id='new-opening')
    service._orders_client.submit_order.assert_awaited_once()
    assert next(iter(service._protective_stops.values())).order_id == 902
