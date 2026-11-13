"""Current-account release exercises real Gateway, SDK and Risk HTTP contracts.

All Redis data is synthetic. These tests never connect to a broker or live Risk.
"""
import json

import httpx
import pytest

from test_legacy_halt_gateway_contract import build_roundtrip, redis_values
from test_account_identity_scope import snapshot


async def unchanged_state(manager):
    # The release checkpoint is the only added state; financial facts stay intact.
    values = await redis_values(manager)
    return {key: value for key, value in values.items()
            if not key.startswith('risk:global:halt:release_baseline:')}


@pytest.mark.asyncio
async def test_account_settings_first_open_initializes_through_real_gateway_sdk_and_risk(monkeypatch):
    app, sdk, manager, engine, scope, calls = await build_roundtrip(monkeypatch)
    key = 'risk:broker_account:settings:logical'
    await manager.client.delete(key)
    await manager.client.set('risk:account:settings:ibkr_paper', json.dumps({'max_drawdown_ratio': .03}))
    before = await redis_values(manager)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway') as client:
            result = await client.get('/risk/global-settings', params={'broker_account_id': 'logical'})
            assert result.status_code == 200, result.text
            payload = result.json()
            assert payload['settings'] == payload['defaults']
            assert payload['settings']['max_drawdown_ratio'] == .05
            assert json.loads(await manager.client.get(key)) == payload['settings']
            diagnostics = await client.get('/risk/global-halt/diagnostics', params={'broker_account_id': 'logical'})
            assert diagnostics.status_code == 200, diagnostics.text
            assert diagnostics.json()['thresholds']['max_drawdown_ratio'] == .05
            assert diagnostics.json()['daily_halt'] is True, 'initializing settings does not clear a stored halt'
            reopened = await client.get('/risk/global-settings', params={'broker_account_id': 'logical'})
            assert reopened.json()['settings'] == payload['settings']
        for name, value in before.items():
            assert await manager.client.get(name) == value
    finally:
        await sdk.aclose()
@pytest.mark.asyncio
@pytest.mark.parametrize('diagnostics', ['ready', 'unverified', 'no-baseline', 'no-history', 'no-identity'])
async def test_clear_current_halt_has_no_readiness_business_condition(monkeypatch, diagnostics):
    app, sdk, manager, engine, scope, calls = await build_roundtrip(monkeypatch)
    values = await redis_values(manager)
    await engine._cache.set_halt_until('2099-01-01T00:00:00+00:00')
    await engine._cache.save_halt_snapshot({'reason': 'daily', 'synthetic': True})
    identity_key = f'risk:global:scope_identity:{scope}'
    if diagnostics == 'unverified':
        identity = json.loads(values[identity_key])
        identity['sourceBindingVerified'] = False
        values[identity_key] = json.dumps(identity)
    elif diagnostics == 'no-identity':
        values.pop(identity_key)
    elif diagnostics == 'no-baseline':
        for key in list(values):
            if key.startswith('risk:account:daily_equity:'):
                values.pop(key)
    elif diagnostics == 'no-history':
        values[f'risk:account:trade_loss_evidence:{scope}'] = 'UNVERIFIED'
    values['risk:broker_account:settings:logical'] = json.dumps({'max_drawdown_ratio': .1})
    values[f'risk:global:halt:notify:{scope}'] = 'keep-notification-deduplication'
    values['synthetic:orders:ledger'] = 'keep-orders'
    removed = {f'risk:global:halt:{suffix}:{scope}' for suffix in ('daily_active', 'until', 'snapshot')}
    await manager.client.flushdb()
    await manager.client.mset(values)
    before = dict(values)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway') as client:
        result = await client.post('/risk/global-halt/clear', params={'broker_account_id': 'logical'})
        assert result.status_code == 200, result.text
        assert result.json()['cleared'] is True
        readback = await client.get('/risk/global-halt/diagnostics', params={'broker_account_id': 'logical'})
        assert readback.status_code == 200, readback.text
        assert readback.json()['daily_halt'] is False
        assert readback.json()['halt_until'] is None
    assert await unchanged_state(manager) == {key: value for key, value in before.items() if key not in removed}
    assert calls.count(('POST', '/risk/global-halt/clear')) == 1
    assert ('POST', '/risk/global-halt/acknowledge-legacy') not in calls
    await sdk.aclose()


@pytest.mark.asyncio
async def test_clear_selected_account_does_not_clear_other_active_account(monkeypatch):
    app, sdk, manager, engine, selected_scope, calls = await build_roundtrip(monkeypatch)
    await engine._update_drawdown_from_account_snapshot(snapshot('other-actual', 100, logical='other-logical'))
    other_scope = await engine._cache.active_scope()
    assert other_scope != selected_scope
    await engine._cache.set_daily_halt(True)
    await engine._cache.set_halt_until('2099-01-01T00:00:00+00:00')
    await engine._cache.save_halt_snapshot({'reason': 'other-account'})
    before = await redis_values(manager)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway') as client:
        result = await client.post('/risk/global-halt/clear', params={'broker_account_id': 'logical'})
        assert result.status_code == 200 and result.json()['cleared'] is True
        readback = await client.get('/risk/global-status', params={'broker_account_id': 'logical'})
        assert readback.json()['daily_halt'] is False
    for key, value in before.items():
        if key.endswith(':' + other_scope):
            assert await manager.client.get(key) == value
    assert await manager.client.get('risk:global:active_scope') == other_scope
    await sdk.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('authenticated,account,expected', [(False, 'logical', 401), (True, 'other', 404)])
async def test_current_halt_release_preserves_existing_login_and_account_authorization(monkeypatch, authenticated, account, expected):
    app, sdk, manager, engine, scope, calls = await build_roundtrip(monkeypatch, authenticated=authenticated)
    before = await redis_values(manager)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway') as client:
        result = await client.post('/risk/global-halt/clear', params={'broker_account_id': account})
    assert result.status_code == expected
    assert await redis_values(manager) == before
    assert not any(method == 'POST' for method, _ in calls)
    await sdk.aclose()


@pytest.mark.asyncio
async def test_current_halt_release_retains_rules_and_ignores_new_observations_for_24_hours(monkeypatch):
    app, sdk, manager, engine, scope, calls = await build_roundtrip(monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway') as client:
        result = await client.post('/risk/global-halt/clear', params={'broker_account_id': 'logical'})
        assert result.json()['cleared'] is True
        readback = await client.get('/risk/global-status', params={'broker_account_id': 'logical'})
        assert readback.json()['daily_halt'] is False
    await engine._update_drawdown_from_account_snapshot(snapshot('synthetic-live', 50))
    assert not await engine._cache.is_daily_halt()
    from test_halt_release_reassessment import expire_release
    await expire_release(engine)
    assert await engine._cache.is_daily_halt()
    assert await engine._cache.get_day_peak_equity() == 100
    await sdk.aclose()


@pytest.mark.asyncio
async def test_legacy_account_scope_release_without_new_identity_metadata(monkeypatch):
    app, sdk, manager, engine, v2_scope, calls = await build_roundtrip(monkeypatch)
    await manager.client.delete('risk:global:broker_account_scope:logical')
    await manager.client.delete('risk:global:active_scope')
    legacy = 'account:logical'
    await manager.client.set(f'risk:global:halt:until:{legacy}', '2099-01-01T00:00:00+00:00')
    await manager.client.set(f'risk:global:halt:snapshot:{legacy}', '{"reason":"legacy actual halt"}')
    before = await redis_values(manager)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway') as client:
        result = await client.post('/risk/global-halt/clear', params={'broker_account_id': 'logical'})
        assert result.status_code == 200 and result.json()['cleared'] is True
        readback = await client.get('/risk/global-halt/diagnostics', params={'broker_account_id': 'logical'})
        assert readback.json()['daily_halt'] is False and readback.json()['halt_until'] is None
    removed = {f'risk:global:halt:{suffix}:{legacy}' for suffix in ('daily_active', 'until', 'snapshot')}
    assert await unchanged_state(manager) == {key: value for key, value in before.items() if key not in removed}
    assert await manager.client.get(f'risk:global:halt:daily_active:{v2_scope}') == '1'
    await sdk.aclose()


@pytest.mark.asyncio
async def test_storage_failure_is_not_reported_as_success(monkeypatch):
    app, sdk, manager, engine, scope, calls = await build_roundtrip(monkeypatch)
    before = await redis_values(manager)
    def unavailable(**kwargs):
        raise ConnectionError('synthetic unavailable Redis')
    monkeypatch.setattr(manager.client, 'pipeline', unavailable)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url='http://gateway') as client:
        result = await client.post('/risk/global-halt/clear', params={'broker_account_id': 'logical'})
    assert result.status_code >= 500
    assert await redis_values(manager) == before
    await sdk.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('index', ['missing', 'legacy'])
async def test_old_routing_index_clears_matching_actual_current_scope(monkeypatch, index):
    app, sdk, manager, engine, scope, calls = await build_roundtrip(monkeypatch)
    key = 'risk:global:broker_account_scope:logical'
    if index == 'missing':
        await manager.client.delete(key)
    else:
        await manager.client.set(key, 'account:logical')
    await engine._cache.set_halt_until('2099-01-01T00:00:00+00:00')
    await engine._cache.save_halt_snapshot({'reason': 'actual-current-account'})
    before = await redis_values(manager)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway') as client:
        result = await client.post('/risk/global-halt/clear', params={'broker_account_id': 'logical'})
        assert result.status_code == 200 and result.json()['cleared'] is True
        readback = await client.get('/risk/global-halt/diagnostics', params={'broker_account_id': 'logical'})
        assert readback.json()['daily_halt'] is False and readback.json()['halt_until'] is None
    removed = {f'risk:global:halt:{suffix}:{scope}' for suffix in ('daily_active', 'until', 'snapshot')}
    assert await unchanged_state(manager) == {key: value for key, value in before.items() if key not in removed}
    await sdk.aclose()


@pytest.mark.asyncio
async def test_missing_index_does_not_assume_other_active_account_is_selected(monkeypatch):
    app, sdk, manager, engine, original_scope, calls = await build_roundtrip(monkeypatch)
    await manager.client.delete('risk:global:broker_account_scope:logical')
    await engine._update_drawdown_from_account_snapshot(snapshot('other-actual', 100, logical='other-logical'))
    other_scope = await engine._cache.active_scope()
    await engine._cache.set_daily_halt(True)
    before = await redis_values(manager)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway') as client:
        result = await client.post('/risk/global-halt/clear', params={'broker_account_id': 'logical'})
        assert result.status_code == 200 and result.json()['cleared'] is True
    assert await manager.client.get(f'risk:global:halt:daily_active:{other_scope}') == '1'
    assert await manager.client.get(f'risk:global:halt:daily_active:{original_scope}') == '1'
    assert await unchanged_state(manager) == {key: value for key, value in before.items()
                                      if key != 'risk:global:halt:daily_active:account:logical'}
    await sdk.aclose()
