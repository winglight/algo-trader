from datetime import datetime, timezone
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.broker_runner.execution_policy import limit_from_quote, prepare_strategy_execution
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, OrderSide, OrderSource, OrderType, PositionEffect
from src.orders.service import OrderExecutionService, OrderSubmission


class Repository:
    def __init__(self, settings=None, account_id="account-A"):
        self.settings = settings or {}
        self.account_id = account_id

    async def fetch_one(self, sql, params):
        if 'broker_adapter_profiles' in sql:
            return {'current_broker_account_id': self.account_id}
        value = self.settings.get(params[0])
        return {'config_value': json.dumps(value)} if value is not None else None


def client():
    manifest = {'profile_id': 'profile-A', 'adapter_id': 'ibkr_paper', 'environment': 'PAPER', 'capabilities': {
        'order_types': ['MKT', 'LMT'], 'time_in_force': ['DAY', 'GTC'],
        'default_time_in_force': 'DAY', 'asset_classes': ['STK'],
    }}
    return SimpleNamespace(
        get_manifest=AsyncMock(return_value=manifest),
        request_market_snapshot=AsyncMock(side_effect=lambda *a, **k: {
            'timestamp': datetime.now(timezone.utc).isoformat(), 'bid': 99.97, 'ask': 100.01,
        }),
        request_contract_details=AsyncMock(return_value=[{'minTick': '.05'}]),
    )


async def prepare(repo, broker, **kwargs):
    return await prepare_strategy_execution(repo, broker, contract={'secType': 'STK', 'symbol': 'SPY'},
                                            side='BUY', position_effect='OPEN', instrument_id='conid:1', **kwargs)


@pytest.mark.asyncio
async def test_saved_account_settings_price_an_order_and_freeze_provenance():
    repo = Repository({'execution.account.account-A': {'revision': 4, 'settings': {
        'preferences': {'entryOrderType': 'LMT', 'timeInForce': 'GTC'},
        'assetRules': [{'ruleId': 'spy', 'instrumentId': 'conid:1', 'preferences': {'limitOffsetTicks': 2}}],
    }}})
    plan = await prepare(repo, client())
    assert plan['orderType'] == 'LMT'
    assert plan['limitPrice'] == '100.15'
    assert plan['timeInForce'] == 'GTC'
    assert 'accountId' not in plan['snapshot']
    assert 'profileId' not in plan
    assert plan['snapshot']['accountRevision'] == 4
    assert plan['snapshot']['sources']['limitOffsetTicks'] == 'asset:spy'


@pytest.mark.asyncio
async def test_default_market_order_validates_quote_without_inventing_a_limit_price():
    broker = client()
    plan = await prepare(Repository(), broker)
    assert plan['orderType'] == 'MKT'
    assert plan['timeInForce'] == 'DAY'
    broker.request_market_snapshot.assert_awaited_once()
    broker.request_contract_details.assert_not_called()
    assert plan['limitPrice'] is None


@pytest.mark.asyncio
async def test_market_order_also_enforces_configured_quote_age():
    broker = client()
    broker.request_market_snapshot.side_effect = None
    broker.request_market_snapshot.return_value = {'timestamp': '2020-01-01T00:00:00Z', 'bid': 99, 'ask': 100}
    with pytest.raises(ValueError, match='stale'):
        await prepare(Repository(), broker)


@pytest.mark.asyncio
async def test_deployment_preference_is_narrow_and_cannot_enable_market_fallback():
    with pytest.raises(ValueError):
        await prepare(Repository(), client(), preferences={'marketFallback': True})


@pytest.mark.asyncio
async def test_adapter_switch_during_preparation_is_not_silently_rerouted():
    with pytest.raises(ValueError, match='adapter changed'):
        await prepare(Repository(), client(), expected_adapter_id='ccxt_crypto')
    with pytest.raises(ValueError, match='profile changed'):
        await prepare(Repository(), client(), expected_profile_id='old-profile')


@pytest.mark.parametrize('side,expected', [('BUY', '100.15'), ('SELL', '99.85')])
def test_limit_rounding_is_directional_and_uses_real_increment(side, expected):
    now = datetime.now(timezone.utc)
    assert limit_from_quote({'timestamp': now.isoformat(), 'bid': 99.97, 'ask': 100.01}, side=side,
                            tick_size='.05', offset_ticks=2, max_age=5, now=now) == Decimal(expected)


@pytest.mark.parametrize('change', [
    {'timestamp': None}, {'timestamp': '2020-01-01T00:00:00Z'}, {'bid': None},
    {'ask': float('nan')}, {'bid': 101},
])
def test_bad_quote_cannot_become_a_market_order(change):
    now = datetime.now(timezone.utc)
    quote = {'timestamp': now.isoformat(), 'bid': 99, 'ask': 100, **change}
    with pytest.raises(ValueError):
        limit_from_quote(quote, side='BUY', tick_size='.01', offset_ticks=0, max_age=5, now=now)


def test_price_band_boundary_and_independent_quote_timestamp():
    now = datetime.now(timezone.utc)
    quote = {'timestamp': now.isoformat(), 'bid': '.9998', 'ask': '.9999'}
    bands = [{'lowEdge': '0', 'increment': '.0001'}, {'lowEdge': '1', 'increment': '.01'}]
    assert limit_from_quote(quote, side='BUY', tick_size=None, offset_ticks=2, max_age=5,
                            now=now, price_increments=bands) == Decimal('1.01')
    with pytest.raises(ValueError, match='timestamp'):
        limit_from_quote({**quote, 'quoteTimestamp': None}, side='BUY', tick_size='.01', offset_ticks=0, max_age=5, now=now)


@pytest.mark.asyncio
@pytest.mark.parametrize('source,order_type,expected', [
    (OrderSource.STRATEGY, OrderType.MARKET, OrderType.LIMIT),
    (OrderSource.STRATEGY, OrderType.STOP, OrderType.STOP),
    (OrderSource.RISK, OrderType.MARKET, OrderType.MARKET),
    (OrderSource.MANUAL, OrderType.MARKET, OrderType.MARKET),
])
async def test_real_submit_path_applies_preferences_before_persistence_but_preserves_protection(source, order_type, expected):
    repo = Repository({'execution.account.account-A': {'revision': 1, 'settings': {
        'preferences': {'entryOrderType': 'LMT'}, 'assetRules': [],
    }}})
    broker = client()
    async def runner_prepare(**kwargs): return await prepare_strategy_execution(repo, broker, **kwargs)
    broker.prepare_execution = AsyncMock(side_effect=runner_prepare)
    service = OrderExecutionService(repo, OrdersServiceSettings(), ib_client_factory=lambda: broker)
    broker.get_manifest.return_value['capabilities']['order_types'].append('STP')
    service._ensure_broker_switch_allows_submission = AsyncMock()
    service._enforce_global_risk_gate = AsyncMock()
    service._create_pending_record = AsyncMock(return_value=SimpleNamespace(id=None))
    service._submit_to_ib = AsyncMock(return_value=object())
    service._finalise_submission = AsyncMock(return_value=OrderRecord(symbol='SPY'))
    service._maybe_schedule_market_timeout = Mock()
    submission = OrderSubmission(symbol='SPY', sec_type='STK', side=OrderSide.BUY, quantity=1,
                                 order_type=order_type, order_source=source, position_effect=PositionEffect.OPEN,
                                 stop_price=90 if order_type is OrderType.STOP else None)
    await service.submit_order(submission)
    assert submission.order_type is expected
    service._enforce_global_risk_gate.assert_awaited_once()
    service._create_pending_record.assert_awaited_once()
    service._submit_to_ib.assert_awaited_once()
    if source is OrderSource.STRATEGY and order_type is OrderType.MARKET:
        assert submission.limit_price == 100.05
        assert submission.pricing_trace_json['snapshot']['accountRevision'] == 1
        assert 'accountId' not in submission.raw_payload['executionSettings']['snapshot']
    else:
        broker.request_market_snapshot.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("account_id", [None, ""])
async def test_unverified_profile_prepares_order_without_account_binding(account_id):
    repo = Repository({"execution.profile.profile-A": {"revision": 3, "settings": {
        "preferences": {"entryOrderType": "LMT", "timeInForce": "GTC"},
    }}}, account_id=account_id)
    plan = await prepare(repo, client())
    assert plan["orderType"] == "LMT"
    assert plan["limitPrice"] == "100.05"
    assert plan["timeInForce"] == "GTC"
    assert 'profileId' not in plan
    assert "accountId" not in plan["snapshot"]
    assert plan["snapshot"]["accountRevision"] == 3


@pytest.mark.asyncio
async def test_unverified_profile_reaches_actual_order_submission():
    broker = client()
    async def runner_prepare(**kwargs): return await prepare_strategy_execution(Repository(account_id=None), broker, **kwargs)
    broker.prepare_execution = AsyncMock(side_effect=runner_prepare)
    service = OrderExecutionService(Repository(account_id=None), OrdersServiceSettings(), ib_client_factory=lambda: broker)
    service._ensure_broker_switch_allows_submission = AsyncMock()
    service._enforce_global_risk_gate = AsyncMock()
    service._create_pending_record = AsyncMock(return_value=SimpleNamespace(id=None))
    service._submit_to_ib = AsyncMock(return_value=object())
    service._finalise_submission = AsyncMock(return_value=OrderRecord(symbol="SPY"))
    service._maybe_schedule_market_timeout = Mock()
    submission = OrderSubmission(symbol="SPY", sec_type="STK", side=OrderSide.BUY, quantity=1,
                                 order_type=OrderType.MARKET, order_source=OrderSource.STRATEGY,
                                 position_effect=PositionEffect.OPEN)
    await service.submit_order(submission)
    service._submit_to_ib.assert_awaited_once()
    assert "accountId" not in submission.pricing_trace_json["snapshot"]


@pytest.mark.asyncio
async def test_unverified_profile_reports_actual_runtime_error():
    broker = client()
    broker.request_market_snapshot.side_effect = RuntimeError("broker connection unavailable")
    with pytest.raises(RuntimeError, match="broker connection unavailable"):
        await prepare(Repository(account_id=None), broker)



@pytest.mark.asyncio
async def test_orders_preparation_and_gate_never_query_or_transmit_connection_identity():
    broker=client()
    broker.check_trading_gate=AsyncMock(return_value={'permitted':True})
    broker.prepare_execution=AsyncMock(return_value={'orderType':'MKT','timeInForce':'DAY','limitPrice':None,'snapshot':{}})
    repo=SimpleNamespace(fetch_one=AsyncMock(side_effect=AssertionError('Orders must not query broker configuration')))
    service=OrderExecutionService(repo,OrdersServiceSettings(),ib_client_factory=lambda:broker)
    submission=OrderSubmission(symbol='SPY',sec_type='STK',side=OrderSide.BUY,quantity=1,
        order_type=OrderType.MARKET,order_source=OrderSource.STRATEGY,position_effect=PositionEffect.OPEN)
    await service._enforce_global_risk_gate(submission)
    await service._apply_execution_preferences(submission)
    broker.check_trading_gate.assert_awaited_once_with()
    args=broker.prepare_execution.call_args.kwargs
    assert set(args)=={'contract','instrument_id','side','position_effect','preferences'}
    assert 'accountId' not in str(submission.raw_payload)
    assert 'profileId' not in str(submission.raw_payload)
    repo.fetch_one.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,price", [(OrderType.LIMIT, 99.25), (OrderType.MARKET, None)])
async def test_copilot_plan_type_and_price_reach_the_native_order_with_account_tif(kind, price):
    broker = client()
    broker.request_market_snapshot.side_effect = AssertionError("Explicit Copilot entries must use their prepared prices")
    repository = Repository(account_id=None)

    async def prepare_native(**kwargs):
        return await prepare_strategy_execution(repository, broker, **kwargs)

    broker.prepare_execution = AsyncMock(side_effect=prepare_native)
    repository.get_by_command_id = AsyncMock(return_value=None)
    service = OrderExecutionService(repository, OrdersServiceSettings(), ib_client_factory=lambda: broker)
    service._ensure_broker_switch_allows_submission = AsyncMock()
    service._enforce_global_risk_gate = AsyncMock()
    service._create_pending_record = AsyncMock(return_value=SimpleNamespace(id=None))
    service._submit_to_ib = AsyncMock(return_value=object())
    service._finalise_submission = AsyncMock(return_value=OrderRecord(symbol="SPY"))
    service._maybe_schedule_market_timeout = Mock()
    owner = "copilot-plan:" + "a" * 64
    submission = OrderSubmission(
        symbol="SPY", sec_type="STK", side=OrderSide.BUY, quantity=1, order_type=kind, limit_price=price,
        order_source=OrderSource.COPILOT, position_effect=PositionEffect.OPEN, intent_type="ENTRY",
        command_id=owner, metrics_owner_id=owner,
        raw_payload={"metadata": {"executionPreferences": {"entryOrderType": "MKT" if price else "LMT", "timeInForce": "GTC"}}},
    )
    await service.submit_order(submission)

    sent = service._submit_to_ib.await_args.kwargs
    assert sent["submission"].order_type is kind
    assert sent["submission"].limit_price == price
    assert sent["tif"] == "GTC"
    broker.request_market_snapshot.assert_not_awaited()
    broker.request_contract_details.assert_not_awaited()
