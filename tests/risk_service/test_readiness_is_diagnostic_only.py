"""BUG310 correction: real scope continuity, without new business entry gates."""
import asyncio
from types import SimpleNamespace

import pytest
from ati_shared_sdk.common.orders import OrderSide
from src.risk_service.routes.evaluation import _build_global_halt_decision
from src.risk_service.schemas import OrderEvaluationPayload
from test_account_identity_scope import runtime, snapshot, Manager


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['no_identity', 'no_equity', 'unverified_history', 'unavailable_history'])
@pytest.mark.parametrize('stored_halt', [False, True])
async def test_real_risk_admission_uses_only_existing_halt(case, stored_halt):
    r = runtime()
    if case == 'no_identity':
        await r._cache.bind_broker_account('logical')
    elif case == 'no_equity':
        await r._cache.bind_scope(adapter_id='ibkr_paper', account='SYNTHETIC',
                                  broker_account_id='logical', broker_account_identity_verified=True)
    else:
        await r._update_drawdown_from_account_snapshot(snapshot('SYNTHETIC', 100))
        if case == 'unavailable_history':
            class Unavailable:
                async def list_orders(self, params): raise RuntimeError('synthetic unavailable')
            r._orders_client = Unavailable()
            await r._evaluate_loss_streak_trades()
    await r._cache.set_daily_halt(stored_halt)
    # Runtime binds active scope for an actual evaluation; legacy lookup is pinned here.
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        redis_manager=r._cache._manager)))
    if case != 'no_identity':
        request.app.state.global_runtime = r
    else:
        r._cache._manager.client.values['risk:global:active_scope'] = 'account:logical'
    payload = OrderEvaluationPayload(symbol='MES', side=OrderSide.BUY, quantity=1)
    decision = await _build_global_halt_decision(payload, request)
    assert (decision is not None) is stored_halt
    diagnostics = await r.describe_halt_status(broker_account_id='logical')
    assert diagnostics['halt_active'] is stored_halt
    assert diagnostics['halt_scope'] != 'identity'
    assert not any('verified' in item.lower() for item in diagnostics['active_reasons'])


@pytest.mark.asyncio
@pytest.mark.parametrize('initial_logical', [None, 'logical'])
async def test_missing_logical_and_restored_mapping_keep_same_actual_peak(initial_logical):
    r = runtime()
    await r._update_drawdown_from_account_snapshot(snapshot('ACTUAL_A', 10000, logical=initial_logical))
    original_scope = await r._cache.active_scope()
    await r._update_drawdown_from_account_snapshot(snapshot('ACTUAL_A', 9800, logical=None))
    assert await r._cache.active_scope() == original_scope
    await r._update_drawdown_from_account_snapshot(snapshot('ACTUAL_A', 9700, logical='logical'))
    assert await r._cache.active_scope() == original_scope
    assert await r._cache.get_day_peak_equity() == 10000
    assert await r._cache.get_drawdown_ratio() == .03
    assert (await r._cache.load_daily_equity_ledger())['sample_count'] == 3
    await r._evaluate_loss_streak_trades()
    assert (await r._cache.identity_diagnostics())['tradeLossStreakEvidence'] == 'VERIFIED'


@pytest.mark.asyncio
async def test_actual_a_b_a_and_restart_keep_independent_baselines_with_missing_mapping():
    m = Manager()
    r = runtime(m)
    await r._update_drawdown_from_account_snapshot(snapshot('ACTUAL_A', 100000))
    a = await r._cache.active_scope()
    await r._update_drawdown_from_account_snapshot(snapshot('ACTUAL_B', 11040, logical=None))
    b = await r._cache.active_scope()
    assert a != b and await r._cache.get_drawdown_ratio() == 0
    await r._update_drawdown_from_account_snapshot(snapshot('ACTUAL_A', 98000, logical=None))
    assert await r._cache.active_scope() == a
    assert await r._cache.get_drawdown_ratio() == .02
    restarted = runtime(m)
    await restarted._update_drawdown_from_account_snapshot(snapshot('ACTUAL_B', 11040))
    assert await restarted._cache.active_scope() == b
    assert await restarted._cache.get_day_peak_equity() == 11040
    assert await restarted._cache.get_drawdown_ratio() == 0


@pytest.mark.asyncio
async def test_preindex_v2_state_is_adopted_without_copying_or_resetting():
    r = runtime()
    await r._update_drawdown_from_account_snapshot(snapshot('ACTUAL_A', 10000))
    original = await r._cache.active_scope()
    await r._cache.set_daily_halt(True)
    for key in list(r._cache._manager.client.values):
        if key.startswith('risk:global:actual_account_scope:'):
            del r._cache._manager.client.values[key]
    await r._update_drawdown_from_account_snapshot(snapshot('ACTUAL_A', 9000, logical=None))
    assert await r._cache.active_scope() == original
    assert await r._cache.get_day_peak_equity() == 10000
    assert await r._cache.is_daily_halt()


@pytest.mark.asyncio
async def test_concurrent_first_known_and_unknown_logical_observations_share_actual_key():
    r = runtime()
    async def update(logical):
        await r._update_drawdown_from_account_snapshot(snapshot('ACTUAL_A', 10000, logical=logical))
        return await r._cache.active_scope()
    scopes = await asyncio.gather(update(None), update('logical'))
    assert scopes[0] == scopes[1]
    await r._cache.bind_broker_account('logical')
    assert (await r._cache.load_daily_equity_ledger())['sample_count'] == 2


@pytest.mark.asyncio
async def test_distinct_explicit_sim_accounts_keep_existing_logical_isolation():
    r = runtime()
    await r._update_drawdown_from_account_snapshot(snapshot('SIM-001', 10000, logical='logical-a'))
    a = await r._cache.active_scope()
    await r._update_drawdown_from_account_snapshot(snapshot('SIM-001', 1000, logical='logical-b'))
    b = await r._cache.active_scope()
    assert a != b and await r._cache.get_drawdown_ratio() == 0
    await r._update_drawdown_from_account_snapshot(snapshot('SIM-001', 990, logical=None))
    unbound = await r._cache.active_scope()
    assert unbound not in {a, b}
    assert unbound.startswith('actual-unbound:')
    assert await r._cache.get_day_peak_equity() == 990
    assert not await r._cache.is_daily_halt()
    await r._cache.bind_broker_account('logical-b')
    assert await r._cache.get_day_peak_equity() == 1000
    await r._update_drawdown_from_account_snapshot(snapshot('SIM-001', 9800, logical='logical-a'))
    assert await r._cache.active_scope() == a
    assert await r._cache.get_day_peak_equity() == 10000
    assert await r._cache.get_drawdown_ratio() == .02
