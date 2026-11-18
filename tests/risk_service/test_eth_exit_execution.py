"""ETH exits retain their deployment session through Orders and its broker request."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.orders import OrderSide, OrderType
from ati_shared_sdk.common.risk.engine import PositionRiskContext
from ati_shared_sdk.common.risk.models import RiskAction, RiskActionType, RiskEvent, RiskEventLevel
from ati_shared_sdk.common.strategy_orders_api import OrderSubmissionRequest
from src.risk_service.service import RiskService, _PendingOrder
from src.risk_service.spec_runtime import (
    SpecEEStateStore,
    SpecRiskRuntimeRegistry,
    build_spec_runtime_record,
    evaluate_exit_v2,
)
from src.risk_service.state import RiskStateStore

PREMARKET = datetime(2026, 10, 28, 12, 23, tzinfo=timezone.utc)


@pytest.fixture
def clock(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return PREMARKET if tz else PREMARKET.replace(tzinfo=None)
    monkeypatch.setattr('src.risk_service.service.datetime', Clock)


def pending(*, session='ETH', side=OrderSide.SELL, threshold=723.270003, sec_type='STK'):
    action = RiskAction(action=RiskActionType.CLOSE_POSITION, symbol='QQQ', side=side, quantity=100)
    event = RiskEvent(rule_id='spec-ee:qqq:take_profit.rr', symbol='QQQ', message='take profit',
        level=RiskEventLevel.INFO, created_at=PREMARKET,
        metrics={'market_session': session, 'market_price': 724.29,
                 **({'take_profit_threshold': threshold} if threshold is not None else {})}, actions=(action,))
    risk = RiskService()
    position = SimpleNamespace(account='DU1', sec_type=sec_type, exchange='NASDAQ', currency='USD', avg_cost=719.27)
    submission = risk._build_order_submission(event, action, position=position)
    return risk, _PendingOrder(event=event, action=action, submission=submission)


@pytest.mark.asyncio
async def test_qqq_take_profit_premarket_reaches_orders_as_outside_rth_limit(clock):
    OrderSubmissionPayload = pytest.importorskip('src.orders.routes.orders',
        reason='Risk-only production images do not bundle the Orders API').OrderSubmissionPayload
    risk, item = pending()
    assert risk._session_exit_market_open(item) == (True, None)
    assert await risk._prepare_extended_hours_exit(item)
    payload = OrderSubmissionPayload.model_validate(item.submission.as_payload())
    native = payload.to_submission()
    assert native.outside_rth is True
    assert native.order_type is OrderType.LIMIT
    assert native.limit_price == 723.27
    assert native.quantity == 100
    assert native.side is OrderSide.SELL
    assert native.exchange == 'SMART'
    assert native.primary_exchange == 'NASDAQ'
    assert native.raw_payload['metadata']['reduce_only'] is True


@pytest.mark.parametrize('session', ['RTH', None, 'CONFLICT'])
def test_rth_or_unresolved_session_does_not_enable_extended_hours(clock, session):
    risk, item = pending(session=session)
    opened, next_open = risk._session_exit_market_open(item)
    assert not opened
    assert next_open == datetime(2026, 10, 28, 13, 30, tzinfo=timezone.utc)
    assert item.submission.outside_rth is None


@pytest.mark.parametrize('instant', [
    datetime(2026, 10, 28, 7, 59, tzinfo=timezone.utc),
    datetime(2026, 10, 29, 0, 0, tzinfo=timezone.utc),
    datetime(2026, 10, 31, 12, 0, tzinfo=timezone.utc),
    datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc),
])
def test_eth_still_blocks_overnight_weekends_and_holidays(monkeypatch, instant):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant
    monkeypatch.setattr('src.risk_service.service.datetime', Clock)
    risk, item = pending()
    assert not risk._session_exit_market_open(item)[0]


@pytest.mark.asyncio
@pytest.mark.parametrize('instant,session,expected', [
    (datetime(2026, 10, 28, 7, 59, tzinfo=timezone.utc), 'ETH', False),
    (PREMARKET, 'RTH', False),
    (PREMARKET, 'ETH', True),
    (datetime(2026, 10, 28, 13, 30, tzinfo=timezone.utc), 'RTH', True),
])
async def test_live_position_stop_uses_owning_strategy_session(monkeypatch, instant, session, expected):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

    monkeypatch.setattr('src.risk_service.service.datetime', Clock)
    registry = SpecRiskRuntimeRegistry()
    for deployment, trading_session in ((1, session), (2, 'ETH')):
        registry.register(build_spec_runtime_record({
            'workflowId': f'wf-{deployment}', 'strategyId': f'qqq-{deployment}', 'specHash': f'hash-{deployment}',
            'metadata': {'symbol': 'QQQ', 'deploymentId': deployment, 'exitMarketSessions': {'QQQ': trading_session}},
            'exitEngineSpec': {
                'schemaVersion': 'ee.v2', 'eeSpecId': f'qqq-exit-{deployment}', 'enabled': True,
                'strategyEESpec': {'scope': 'strategy_position', 'layers': {'risk': [
                    {'ruleId': 'hard_stop.fixed_points', 'layer': 'risk', 'type': 'hardStop', 'enabled': True,
                     'params': {'mode': 'fixed_points', 'unit': 'points', 'value': 2, 'triggerMode': 'realtime_price'}},
                ]}},
            },
        }))
    store = RiskStateStore()
    await store.update_positions({'positions': [{
        'symbol': 'QQQ', 'position': -2, 'avg_cost': 100, 'account': 'FIXTURE',
        'sec_type': 'STK', 'exchange': 'NASDAQ', 'contract_id': 1,
    }]})
    risk = RiskService(state_store=store, spec_runtime_registry=registry, spec_ee_state_store=SpecEEStateStore())
    risk._handle_events = AsyncMock()
    context = PositionRiskContext(symbol='QQQ', account='FIXTURE', contract_id=1, quantity=-2,
        avg_cost=100, market_price=105, market_timestamp=instant,
        position_owner_id='spec-deployment:1', position_workflow_id='wf-1', position_spec_hash='hash-1',
        position_opened_at=instant - timedelta(days=2))

    events = await risk.evaluate_position(context)

    if expected:
        assert len(events) == 1
        assert events[0].metrics['ee_reason'] == 'hard_stop_crossed'
        assert events[0].metrics['market_session'] == session
        risk._handle_events.assert_awaited_once()
    else:
        assert events == ()
        risk._handle_events.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('side,bid,ask,expected', [
    (OrderSide.SELL, 717.263, 717.28, 717.26),
    (OrderSide.BUY, 721.26, 721.273, 721.28),
])
async def test_eth_stop_uses_fresh_executable_quote_not_crossed_stop(clock, side, bid, ask, expected):
    risk, item = pending(side=side, threshold=None)
    risk._state_store = SimpleNamespace(get_price=AsyncMock(return_value=SimpleNamespace(
        bid=bid, ask=ask, timestamp=PREMARKET)))
    assert await risk._prepare_extended_hours_exit(item)
    assert item.submission.order_type is OrderType.LIMIT
    assert item.submission.limit_price == expected


@pytest.mark.asyncio
async def test_eth_stop_never_prices_from_stale_quote_or_event_mark(clock):
    risk, item = pending(threshold=None)
    risk._state_store = SimpleNamespace(get_price=AsyncMock(return_value=SimpleNamespace(
        bid=717.26, ask=717.28, timestamp=PREMARKET-timedelta(minutes=10))))
    assert not await risk._prepare_extended_hours_exit(item)
    assert item.submission.order_type is OrderType.MARKET
    assert risk._exit_logs[-1]['details']['reason'] == 'eth_exit_quote_unavailable'


@pytest.mark.asyncio
async def test_eth_keeps_existing_execution_plan_limit(clock):
    risk, item = pending()
    item.submission.order_type = OrderType.LIMIT
    item.submission.limit_price = 724.0
    assert await risk._prepare_extended_hours_exit(item)
    assert item.submission.limit_price == 724.0


@pytest.mark.asyncio
async def test_rth_keeps_existing_market_execution(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 10, 28, 15, 0, tzinfo=timezone.utc)
    monkeypatch.setattr('src.risk_service.service.datetime', Clock)
    risk, item = pending()
    assert await risk._prepare_extended_hours_exit(item)
    assert item.submission.order_type is OrderType.MARKET


def test_option_exit_does_not_inherit_stock_extended_hours(clock):
    risk, item = pending(sec_type='OPT')
    assert item.submission.outside_rth is None
    assert not risk._session_exit_market_open(item)[0]


@pytest.mark.asyncio
async def test_queue_submits_eth_exit_instead_of_market_closed(clock):
    risk, item = pending()
    risk._prepare_close_order = AsyncMock(return_value=(True, None, 'DU1'))
    risk._acquire_exit_cooldown = AsyncMock(return_value=(True, None))
    risk._cancel_previous_order_runner_exit_order = AsyncMock(return_value=True)
    risk._resolve_rule_exit_cooldown_seconds = AsyncMock(return_value=0)
    client = SimpleNamespace(submit_order=AsyncMock(return_value={'id': 1, 'status': 'Submitted'}))
    risk._order_queue.append(item)
    await risk._process_order_queue(client)
    client.submit_order.assert_awaited_once()
    sent = client.submit_order.await_args.args[0]
    assert sent.outside_rth and sent.order_type is OrderType.LIMIT and sent.limit_price == 723.27
    assert not any(log['details'].get('reason') == 'market_closed' for log in risk._exit_logs)


@pytest.mark.asyncio
async def test_real_rr_decision_retains_eth_session_and_take_profit_threshold(clock):
    rec = build_spec_runtime_record({
        'workflowId':'wf-qqq','strategyId':'qqq','specHash':'hash-qqq',
        'metadata':{'deploymentId':43, 'exitMarketSessions':{'QQQ':'ETH'}},
        'exitEngineSpec':{'schemaVersion':'ee.v2','eeSpecId':'qqq-exit','enabled':True,
            'strategyEESpec':{'scope':'strategy_position','layers':{
                'risk':[{'ruleId':'hard_stop.fixed_points','layer':'risk','type':'hardStop','enabled':True,
                         'params':{'mode':'fixed_points','unit':'points','value':2}}],
                'profit':[{'ruleId':'take_profit.rr','layer':'profit','type':'takeProfit','enabled':True,
                           'params':{'mode':'risk_reward','rr':2,'triggerMode':'realtime_price','orderType':'limit'}}]}}}})
    ctx = PositionRiskContext(symbol='QQQ', account='DU1', quantity=100, avg_cost=719.270003,
                              market_price=724.29)
    decision = evaluate_exit_v2(record=rec,symbol='QQQ',quantity=100,avg_cost=ctx.avg_cost,
                               market_price=ctx.market_price,side='long',state_store=SpecEEStateStore())
    assert decision['action']['type'] == 'EXIT_POSITION'
    risk = RiskService()
    event = risk._spec_exit_event_from_decision(record=rec,context=ctx,decision=decision,decision_trace_id='trace')
    assert event.metrics['market_session'] == 'ETH'
    assert event.metrics['take_profit_threshold'] == pytest.approx(723.270003)
    position = SimpleNamespace(account='DU1',sec_type='STK',exchange='NASDAQ',currency='USD',avg_cost=ctx.avg_cost)
    submission = risk._build_order_submission(event,event.actions[0],position=position)
    item = _PendingOrder(event=event,action=event.actions[0],submission=submission)
    assert risk._session_exit_market_open(item)[0]
    assert await risk._prepare_extended_hours_exit(item)
    assert submission.limit_price == 723.27


def test_native_tp_target_keeps_outside_rth(clock):
    risk = RiskService()
    ctx = PositionRiskContext(symbol='QQQ',account='DU1',quantity=100,avg_cost=719.27,market_price=720,
                              position_opened_at=(PREMARKET-timedelta(hours=1)).isoformat())
    record = SimpleNamespace(metadata={'deploymentId':43,'exitMarketSessions':{'QQQ':'ETH'}},
                             strategy_id='qqq', workflow_id='wf-qqq',spec_hash='hash')
    position = SimpleNamespace(sec_type='STK',currency='USD',exchange='NASDAQ',
                               contract_id=320227571,local_symbol='QQQ')
    target = risk._build_spec_take_profit_submission(record=record,context=ctx,
        decision={'action':{'type':'PLACE_TAKE_PROFIT'}},decision_trace_id='trace',
        target_price=723.27,position_state=position)
    assert target.as_payload()['outside_rth'] is True
    assert target.order_type is OrderType.LIMIT


def test_eth_protection_keeps_price_subscription_active_before_rth(clock):
    risk = RiskService()
    risk._spec_runtime_registry = SimpleNamespace(records_for_symbol=lambda symbol: [SimpleNamespace(
        metadata={'exitMarketSessions':{'QQQ':'ETH'}})])
    assert risk._market_data_subscription_open('QQQ', PREMARKET) == (True, None)


def test_eth_protection_propagates_calendar_and_replaces_old_rth_owner(clock):
    from ati_shared_sdk.common.market_data.bootstrap import MarketDataSubscriptionBootstrapper
    risk = RiskService()
    risk._spec_runtime_registry = SimpleNamespace(records_for_symbol=lambda symbol: [SimpleNamespace(
        metadata={'exitMarketSessions': {'QQQ': 'ETH'}})])
    metadata = risk._build_subscription_metadata('QQQ', None, {'position'}, {'latest_price'})
    request = MarketDataSubscriptionBootstrapper._build_start_request(owner_id='risk-service',
        source='risk-service', symbol='QQQ', streams=frozenset({'latest_price'}), metadata=metadata)
    assert request.bar_use_rth is False
    status = SimpleNamespace(symbol='QQQ', subscription_id='QQQ',
        latest_price_subscribers=[{'owner_id': 'risk-service'}], metadata={})
    assert not risk._downstream_subscription_has_owner([status], ('QQQ', None),
        owner_id='risk-service', stream='latest_price')
    status.metadata = metadata
    assert risk._downstream_subscription_has_owner([status], ('QQQ', None),
        owner_id='risk-service', stream='latest_price')


@pytest.mark.asyncio
async def test_late_eth_snapshot_wakes_price_restoration_without_atr():
    risk = RiskService()
    records = []
    risk._spec_runtime_registry = SimpleNamespace(records_for_symbol=lambda symbol: list(records))
    risk._spec_atr_subscription_targets_for_symbol = lambda symbol: ()
    async def load(symbol):
        records.append(SimpleNamespace(metadata={'exitMarketSessions':{'QQQ':'ETH'}}))
        return True
    risk.set_spec_runtime_loader(load)
    from unittest.mock import Mock
    risk._request_market_data_refresh = Mock()
    await risk.reload_spec_runtime_for_symbols(['QQQ'])
    risk._request_market_data_refresh.assert_called_once()
