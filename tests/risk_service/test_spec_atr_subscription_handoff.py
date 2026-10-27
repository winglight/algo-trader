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
