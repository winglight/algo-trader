"""BUG414 diagnosis: real Risk HTTP clear -> real Orders Redis gate, no broker calls."""
from types import SimpleNamespace
import httpx
import pytest
from fastapi import FastAPI
from test_account_identity_scope import Manager, runtime, snapshot
from test_verified_global_risk_gate import scenario, submission
from src.risk_service.routes.global_settings import router
from src.orders.service import OrderExecutionError

@pytest.mark.asyncio
async def test_selected_same_scope_clear_is_observed_by_orders():
    manager = Manager()
    engine = runtime(manager)
    await engine._update_drawdown_from_account_snapshot(snapshot('actual',100))
    await engine._cache.set_daily_halt(True)
    _, _, _, orders = scenario()
    orders._broker_manifest_cache['adapter_id'] = 'ibkr_paper'
    orders._redis_manager = manager
    with pytest.raises(OrderExecutionError, match='risk_global_halt'):
        await orders._enforce_global_risk_gate(submission())
    app = FastAPI(); app.state.redis_manager = manager; app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://fixture') as client:
        result = await client.post('/risk/global-halt/clear',params={'broker_account_id':'logical'})
        assert result.status_code == 200 and result.json()['cleared'] is True
    await orders._enforce_global_risk_gate(submission())
    # New genuine loss can halt again; clear must not disable configured rules.
    await engine._update_drawdown_from_account_snapshot(snapshot('actual',90))
    with pytest.raises(OrderExecutionError, match='risk_global_halt'):
        await orders._enforce_global_risk_gate(submission())

@pytest.mark.asyncio
async def test_clear_different_logical_scope_must_not_clear_active_orders_scope():
    manager = Manager(); engine = runtime(manager)
    await engine._update_drawdown_from_account_snapshot(snapshot('selected',100))
    await engine._cache.set_daily_halt(True)
    selected_scope=await engine._cache.active_scope()
    await engine._update_drawdown_from_account_snapshot(snapshot('actual-other',100,logical=None))
    active_scope=await engine._cache.active_scope()
    assert selected_scope != active_scope
    await engine._cache.set_daily_halt(True)
    _, _, _, orders = scenario(); orders._broker_manifest_cache['adapter_id']='ibkr_paper'; orders._redis_manager=manager
    app=FastAPI(); app.state.redis_manager=manager; app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://fixture') as client:
        result=await client.post('/risk/global-halt/clear',params={'broker_account_id':'logical'})
        assert result.json()['cleared'] is True
    assert f'risk:global:halt:daily_active:{selected_scope}' not in manager.client.values
    assert manager.client.values[f'risk:global:halt:daily_active:{active_scope}']=='1'
    with pytest.raises(OrderExecutionError,match='risk_global_halt'):
        await orders._enforce_global_risk_gate(submission())

@pytest.mark.asyncio
async def test_trusted_profile_target_does_not_follow_mismatched_adapter_scope():
    from unittest.mock import AsyncMock
    manager=Manager(); engine=runtime(manager)
    await engine._update_drawdown_from_account_snapshot(snapshot('selected',100))
    selected_scope=await engine._cache.active_scope()
    await engine._cache.set_daily_halt(True)
    await engine._update_drawdown_from_account_snapshot(snapshot('other',100,logical=None))
    other_scope=await engine._cache.active_scope()
    await engine._cache.set_daily_halt(True)
    _,_,_,orders=scenario(); orders._redis_manager=manager
    orders._broker_manifest_cache.update(adapter_id='ibkr_paper',profile_id='trusted-profile')
    orders._repository=SimpleNamespace(fetch_one=AsyncMock(return_value={'current_broker_account_id':'logical'}))
    app=FastAPI(); app.state.redis_manager=manager; app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://fixture') as client:
        response=await client.post('/risk/global-halt/clear',params={'broker_account_id':'logical'})
        assert response.json()['currentAccountRiskStillApplies'] is False
        assert response.json()['resetScopeHash']
    # Clears only the selected account, not the currently connected other account.
    assert f'risk:global:halt:daily_active:{selected_scope}' not in manager.client.values
    assert manager.client.values[f'risk:global:halt:daily_active:{other_scope}']=='1'
    # This is only Risk admission. Runner must independently reject target mismatch.
    await orders._enforce_global_risk_gate(submission(raw_payload={'broker_account_id':'spoofed'}))
    await engine._cache.bind_broker_account('logical'); await engine._cache.set_daily_halt(True)
    with pytest.raises(OrderExecutionError,match='risk_global_halt'):
        await orders._enforce_global_risk_gate(submission())

@pytest.mark.asyncio
async def test_new_halt_after_atomic_reset_is_reported_not_false_success():
    manager=Manager(); engine=runtime(manager)
    await engine._update_drawdown_from_account_snapshot(snapshot('actual',100))
    scope=await engine._cache.active_scope()
    await engine._cache.set_daily_halt(True)
    original_delete=manager.client.delete
    async def delete_then_new_event(*keys):
        result=await original_delete(*keys)
        if f'risk:global:halt:daily_active:{scope}' in keys:
            manager.client.values[f'risk:global:halt:daily_active:{scope}']='1'
            manager.client.values[f'risk:global:halt:notify:{scope}:daily']='new-event'
        return result
    manager.client.delete=delete_then_new_event
    app=FastAPI(); app.state.redis_manager=manager; app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://fixture') as client:
        response=await client.post('/risk/global-halt/clear',params={'broker_account_id':'logical'})
        assert response.json()['cleared'] is False
        assert response.json()['currentAccountRiskStillApplies'] is True
        assert manager.client.values[f'risk:global:halt:notify:{scope}:daily']=='new-event'


@pytest.mark.asyncio
async def test_reset_does_not_clear_rebound_target_or_report_it_clear():
    manager=Manager(); engine=runtime(manager)
    await engine._update_drawdown_from_account_snapshot(snapshot('actual',100))
    scope=await engine._cache.active_scope()
    await engine._cache.set_daily_halt(True)
    original_delete=manager.client.delete
    async def delete_then_rebind(*keys):
        result=await original_delete(*keys)
        if f'risk:global:halt:daily_active:{scope}' in keys:
            manager.client.values['risk:global:broker_account_scope:logical']='new-target'
            manager.client.values['risk:global:halt:daily_active:new-target']='1'
        return result
    manager.client.delete=delete_then_rebind
    app=FastAPI(); app.state.redis_manager=manager; app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://fixture') as client:
        response=await client.post('/risk/global-halt/clear',params={'broker_account_id':'logical'})
        assert response.json()['cleared'] is False
        assert response.json()['targetChanged'] is True
        assert manager.client.values['risk:global:halt:daily_active:new-target']=='1'
