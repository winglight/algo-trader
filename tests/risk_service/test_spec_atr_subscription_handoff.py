"""SPEC snapshot arrival must wake ATR subscription restoration (no polling)."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.market_data.bootstrap import SubscriptionEnsureResult
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
from src.risk_service.state import RiskStateStore
from src.risk_service.spec_runtime import SpecRiskRuntimeRegistry, SpecEEStateStore
from tests.risk_service.test_spec_ee_arbitration import _trailing_registry

@pytest.mark.asyncio
async def test_late_spec_arrival_restores_atr_without_another_position_change():
    registry = SpecRiskRuntimeRegistry()
    store = RiskStateStore(position_epsilon=1e-6)
    positions = await store.update_positions({'positions':[{'symbol':'MNQ', 'position':1, 'avg_cost':20000}]})
    service = RiskService(RiskServiceSettings(), state_store=store,
        spec_runtime_registry=registry, spec_ee_state_store=SpecEEStateStore())
    service._market_data_subscription_open = lambda *_: (True,None)
    ensure_calls=[]
    subscriptions={}
    bars=[{'timestamp':(datetime(2026,10,27,12,tzinfo=timezone.utc)+timedelta(minutes=5*i)).isoformat(),
        'high':20010.,'low':19990.,'close':20000.} for i in range(16)]
    async def ensure(owner,symbol,timeframe,*args,**kwargs):
        ensure_calls.append((symbol,timeframe))
        subscriptions[(symbol,timeframe)]=SimpleNamespace(symbol=symbol,timeframe=timeframe,
            subscription_id=f"{symbol}|{timeframe}" if timeframe else symbol,
            subscribers=[{"owner_id":owner}],
            latest_price_subscribers=[{"owner_id":owner}] if timeframe is None else [],
            bar_subscribers=[{"owner_id":owner}] if timeframe else [], historical_bars=bars if timeframe else [])
        return SubscriptionEnsureResult(success=True,subscription_id=symbol,attempts=1,
            historical_bars=bars if timeframe else [])
    async def list_subscriptions():
        return list(subscriptions.values())
    helper=SimpleNamespace(ensure_subscription=ensure,list_subscriptions=list_subscriptions,
        fetch_historical=AsyncMock(return_value=SimpleNamespace(items=[])))
    service.configure_market_data_helper(helper,owner_id='risk-service')
    # Same scheduling as account.positions: subscription refresh is queued before
    # the asynchronous SPEC loader returns its authoritative snapshot.
    service.request_market_data_refresh_for_positions(positions)
    await service._subscription_refresh_task
    assert ensure_calls == [('MNQ',None)]
    async def loader(symbol):
        await asyncio.sleep(0)
        registry.replace_for_symbol(symbol,_trailing_registry().records())
    service.set_spec_runtime_loader(loader)
    await service.exit_engine_summary(symbol='MNQ')
    if service._subscription_refresh_task:
        await service._subscription_refresh_task
    assert ('MNQ','bar_5m') in ensure_calls
    assert await store.get_atr('MNQ','5m') == pytest.approx(20.)
    summary=await service.exit_engine_summary(symbol='MNQ')
    assert summary['items'][0]['runtime']['stop_loss_price'] is not None
    assert summary['items'][0]['runtime']['take_profit_price'] is not None
    # An unchanged position/snapshot does not turn ticks into control polling.
    count=len(ensure_calls)
    service.request_market_data_refresh_for_positions(positions)
    await service.exit_engine_summary(symbol='MNQ')
    await asyncio.sleep(0)
    assert len(ensure_calls)==count

@pytest.mark.asyncio
@pytest.mark.parametrize('change,expected_refresh', [
    ('unchanged',False),('timeframe',True),('removed',True),('unavailable',False),('non_atr',False),
])
async def test_only_effective_spec_dependency_changes_wake_restoration(change,expected_refresh):
    from unittest.mock import Mock
    from tests.risk_service.test_spec_ee_arbitration import _fixed_points_registry
    registry = _trailing_registry() if change != 'non_atr' else SpecRiskRuntimeRegistry()
    store=RiskStateStore(position_epsilon=1e-6)
    await store.update_positions({'positions':[{'symbol':'MNQ','position':1,'avg_cost':20000}]})
    service=RiskService(RiskServiceSettings(),state_store=store,spec_runtime_registry=registry, spec_ee_state_store=SpecEEStateStore())
    refresh=Mock()
    service._request_market_data_refresh=refresh
    async def loader(symbol):
        if change=='unavailable':
            raise RuntimeError('synthetic unavailable authoritative snapshot')
        records=list((_fixed_points_registry() if change=='non_atr' else _trailing_registry()).records())
        if change=='timeframe':
            records[0].exit_engine_spec.strategy_ee_spec.runtime.timeframe='15m'
        if change=='removed':
            records=[]
        registry.replace_for_symbol(symbol,records)
    service.set_spec_runtime_loader(loader)
    await service.exit_engine_summary(symbol='MNQ')
    assert refresh.call_count==int(expected_refresh)
    if change=='unavailable':
        assert 'MNQ' in service._spec_runtime_snapshot_unavailable
    if change=='timeframe':
        targets=await service._collect_position_latest_price_subscription_targets()
        assert ('MNQ','bar_15m') in targets
        assert ('MNQ','bar_5m') not in targets
    # A second identical successful snapshot is not another control-plane signal.
    refresh.reset_mock()
    await service.exit_engine_summary(symbol='MNQ')
    assert refresh.call_count==0

@pytest.mark.asyncio
async def test_spec_bar_target_uses_same_canonical_key_as_downstream_and_legacy():
    store=RiskStateStore(position_epsilon=1e-6)
    await store.update_positions({'positions':[{'symbol':'MNQ','position':1,'avg_cost':20000}]})
    service=RiskService(RiskServiceSettings(),state_store=store,spec_runtime_registry=_trailing_registry())
    targets=await service._collect_position_latest_price_subscription_targets()
    status=SimpleNamespace(symbol='MNQ',timeframe='bar_5m',subscription_id='MNQ|bar_5m')
    assert service._subscription_key_from_status(status) in targets
    assert ('MNQ','5m') not in targets

@pytest.mark.asyncio
async def test_explicit_deployment_reload_also_notifies_only_changed_atr_dependencies():
    from unittest.mock import Mock
    registry=SpecRiskRuntimeRegistry()
    service=RiskService(RiskServiceSettings(),spec_runtime_registry=registry)
    refresh=Mock()
    service._request_market_data_refresh=refresh
    service.request_session_review=Mock()
    async def loader(symbol):
        registry.replace_for_symbol(symbol,_trailing_registry().records())
        return True
    service.set_spec_runtime_loader(loader)
    assert await service.reload_spec_runtime_for_symbols(['MNQ']) == {'MNQ':True}
    refresh.assert_called_once()
    await service.reload_spec_runtime_for_symbols(['MNQ'])
    refresh.assert_called_once()


@pytest.mark.asyncio
async def test_existing_downstream_bar_owner_seeds_contract_atr_after_risk_restart():
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions({'positions': [{'symbol': 'MNQ', 'position': 1, 'avg_cost': 20000,
                                                'contract_id': 123, 'local_symbol': 'MNQ-test'}]})
    service = RiskService(RiskServiceSettings(), state_store=store, spec_runtime_registry=_trailing_registry())
    service._market_data_subscription_open = lambda *_: (True, None)
    bars = [{'timestamp': (datetime(2026, 10, 27, 12, tzinfo=timezone.utc) + timedelta(minutes=5*i)).isoformat(),
             'high': 20010., 'low': 19990., 'close': 20000.} for i in range(16)]
    statuses = [SimpleNamespace(symbol='MNQ', timeframe=timeframe,
        subscription_id='MNQ' + ('|bar_5m' if timeframe else ''),
        subscribers=[{'owner_id': 'risk-service'}],
        latest_price_subscribers=[{'owner_id': 'risk-service'}] if not timeframe else [],
        bar_subscribers=[{'owner_id': 'risk-service'}] if timeframe else [],
        historical_bars=bars if timeframe else [], symbol_state={'contractId': 123, 'localSymbol': 'MNQ-test'})
        for timeframe in (None, 'bar_5m')]
    helper = SimpleNamespace(list_subscriptions=AsyncMock(return_value=statuses), ensure_subscription=AsyncMock())
    service.configure_market_data_helper(helper, owner_id='risk-service')
    await service.refresh_market_data_subscriptions(reconcile_downstream=True)
    helper.ensure_subscription.assert_not_awaited()
    assert await store.get_atr('MNQ', '5m', contract_id=123) == pytest.approx(20)


@pytest.mark.parametrize('owner_metadata,expected', [({'bar_use_rth': False}, True), ({'bar_use_rth': True}, False), ({}, False)])
def test_eth_owner_request_metadata_is_verified_without_trusting_other_owners(owner_metadata, expected):
    service = RiskService(RiskServiceSettings())
    service._has_extended_hours_exit = lambda symbol: True
    status = SimpleNamespace(symbol='MNQ', subscription_id='MNQ',
        metadata={'latest_price': {'diagnostics': {'active': True}}},
        latest_price_subscribers=[{'owner_id': 'risk-service', 'metadata': owner_metadata},
                                  {'owner_id': 'someone-else', 'metadata': {'bar_use_rth': False}}])
    assert service._downstream_subscription_has_owner([status], ('MNQ', None),
        owner_id='risk-service', stream='latest_price') is expected


@pytest.mark.asyncio
async def test_sdk_history_request_explicitly_loads_only_qualified_subscription():
    import httpx
    from ati_shared_sdk.common.market_data.api import MarketDataServiceClient
    from ati_shared_sdk.common.market_data.bootstrap import MarketDataSubscriptionBootstrapper
    calls = []
    bars = [{'timestamp': (datetime(2026, 10, 27, 12, tzinfo=timezone.utc) + timedelta(minutes=5*i)).isoformat(),
             'high': 20010., 'low': 19990., 'close': 20000.} for i in range(16)]
    def handle(request):
        calls.append(dict(request.url.params))
        return httpx.Response(200, json=[{'subscription_id': 'MNQ|bar_5m', 'symbol': 'MNQ',
            'symbol_metadata': {'symbol': 'MNQ', 'contractId': 123, 'localSymbol': 'MNQ-test'},
            'historical_bars': bars if request.url.params.get('include_historical') == 'true' else None}])
    client = MarketDataServiceClient('http://market', transport=httpx.MockTransport(handle))
    helper = MarketDataSubscriptionBootstrapper('http://market', client=client)
    service = RiskService(RiskServiceSettings(), state_store=RiskStateStore(position_epsilon=1e-6),
                          spec_runtime_registry=_trailing_registry())
    service.configure_market_data_helper(helper, owner_id='risk-service')
    try:
        await helper.list_subscriptions()
        value = await service._seed_atr_from_subscription_cache(symbol='MNQ', target_timeframe='5m', source_timeframe='5m')
        assert value == pytest.approx(20)
        assert await service._state_store.get_atr('MNQ', '5m', contract_id=123) == pytest.approx(20)
        assert calls == [{'include_historical': 'false'},
                         {'include_historical': 'true', 'subscription_id': 'MNQ|bar_5m'}]
    finally:
        await client.aclose()
