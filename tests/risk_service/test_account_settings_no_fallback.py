"""Account policies initialize persisted defaults without retired policy fallback."""
import asyncio
import json
from dataclasses import asdict
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from ati_shared_sdk.common.risk_api import GlobalRiskHaltDiagnosticsResponse
from src.risk_service.global_state import GlobalRiskCache, GlobalRiskRuntime, GlobalRiskSettings
from src.risk_service.config import RiskServiceSettings
from src.risk_service.routes import global_settings as routes
from tests.risk_service.test_account_identity_scope import Manager, snapshot

POLICY = asdict(GlobalRiskSettings(.05, 3, 2, 1))


@pytest.mark.asyncio
@pytest.mark.parametrize('configured', [False, True])
async def test_clear_then_account_update_cannot_rearm_from_retired_three_percent_policy(monkeypatch, configured):
    actor, manager, _ = runtime()
    cache = actor._cache
    manager.client.values['risk:account:settings:ibkr_paper'] = json.dumps({**POLICY, 'max_drawdown_ratio': .03})
    if configured:
        await cache.save_settings(GlobalRiskSettings(.05, 3, 2, 1), broker_account_id='logical')
    await actor._update_drawdown_from_account_snapshot(snapshot('SYNTHETIC', 10000))
    await cache.set_daily_halt(True)
    await cache.save_halt_snapshot({'scope': 'daily', 'thresholds': {'max_drawdown_ratio': .03}})
    await cache.set_halt_notification('daily', 'previous-window')
    import fakeredis.aioredis
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    await redis.mset(manager.client.values)
    manager.client = redis
    monkeypatch.setattr(routes, '_get_cache', lambda request: GlobalRiskCache(manager))
    response = await routes.clear_global_halt(SimpleNamespace(), broker_account_id='logical')
    assert response['cleared'] is True
    assert await cache.get_halt_notification('daily') is None
    for _ in range(3):
        await actor._update_drawdown_from_account_snapshot(snapshot('SYNTHETIC', 9667))
        result = await actor.describe_halt_status(broker_account_id='logical')
        assert result['daily_halt'] is False and result['halt_active'] is False
        assert result['trigger_snapshot'] is None
        assert result['thresholds']['max_drawdown_ratio'] == .05
        assert result['triggers']['drawdown'] is False
        GlobalRiskHaltDiagnosticsResponse.model_validate(result)
    await redis.aclose()


def runtime():
    manager = Manager()
    pubsub = SimpleNamespace(publish=AsyncMock())
    actor = GlobalRiskRuntime(RiskServiceSettings(), manager, pubsub, None)
    return actor, manager, pubsub


@pytest.mark.asyncio
async def test_missing_account_policy_is_persisted_and_enforced_without_retired_fallback():
    actor, manager, _ = runtime()
    manager.client.values['risk:account:settings:ibkr_paper'] = json.dumps({**POLICY, 'max_drawdown_ratio': .03})
    manager.client.values['risk:global:settings'] = json.dumps({**POLICY, 'max_drawdown_ratio': .01})
    await actor._update_drawdown_from_account_snapshot(snapshot('SYNTHETIC', 10000))
    assert json.loads(manager.client.values['risk:broker_account:settings:logical']) == POLICY
    await actor._update_drawdown_from_account_snapshot(snapshot('SYNTHETIC', 9600))
    assert not await actor._cache.is_daily_halt(), 'the retired 3% threshold must not be used'
    result = await actor.describe_halt_status(broker_account_id='logical')
    assert result['settings_status'] == 'CONFIGURED'
    assert result['evaluation_status'] == 'EVALUATED'
    assert result['thresholds']['max_drawdown_ratio'] == .05
    assert result['triggers']['drawdown'] is False
    await actor._update_drawdown_from_account_snapshot(snapshot('SYNTHETIC', 9400))
    assert await actor._cache.is_daily_halt(), 'the persisted default is a real enforced policy'
    parsed = GlobalRiskHaltDiagnosticsResponse.model_validate(await actor.describe_halt_status(broker_account_id='logical'))
    assert parsed.daily_halt and parsed.triggers.drawdown is True
    restarted = GlobalRiskCache(manager)
    assert asdict(await restarted.load_settings(broker_account_id='logical')) == POLICY


@pytest.mark.asyncio
async def test_initializing_defaults_neither_clears_existing_halt_nor_rewrites_history():
    actor, manager, _ = runtime()
    await actor._cache.save_settings(GlobalRiskSettings(.03, 3, 2, 1), broker_account_id='logical')
    await actor._update_drawdown_from_account_snapshot(snapshot('SYNTHETIC', 10000))
    await actor._update_drawdown_from_account_snapshot(snapshot('SYNTHETIC', 9600))
    historical = await actor._cache.load_halt_snapshot()
    manager.client.values.pop('risk:broker_account:settings:logical')
    until = datetime(2099, 1, 1, tzinfo=timezone.utc)
    await actor._cache.set_halt_until(until)
    assert asdict(await actor._cache.load_settings()) == POLICY
    assert await actor._cache.is_daily_halt()
    assert datetime.fromisoformat(await actor._cache.get_halt_until()) == until
    assert await actor._cache.load_halt_snapshot() == historical
    result = await actor.describe_halt_status(broker_account_id='logical')
    assert result['triggers']['drawdown'] is False
    assert result['trigger_snapshot']['thresholds']['max_drawdown_ratio'] == .03
    assert result['trigger_snapshot']['triggers']['drawdown'] is True
    assert result['halt_active'] is True
    GlobalRiskHaltDiagnosticsResponse.model_validate(result)


@pytest.mark.asyncio
async def test_invalid_config_warning_deduplicates_across_timers_and_restart_and_recovers_once():
    actor, manager, pubsub = runtime()
    manager.client.values['risk:broker_account:settings:logical'] = '{}'
    await actor._cache.bind_scope(adapter_id='ibkr_paper', account='SECRET_ACCOUNT', broker_account_id='logical')
    for _ in range(3):
        await actor._evaluate_daily_halt()
        await actor._arm_weekend_close()
    notices = [call.args[1] for call in pubsub.publish.await_args_list if call.args[0] == 'notifications']
    assert len(notices) == 1
    assert notices[0]['metadata']['event'] == 'ACCOUNT_RISK_SETTINGS_REQUIRED'
    assert 'NOT_EVALUATED' in notices[0]['metadata']['localized_content']['en']['message']
    assert 'SECRET_ACCOUNT' not in json.dumps(notices)
    assert 'logical' not in json.dumps(notices)
    second = GlobalRiskRuntime(RiskServiceSettings(), manager, pubsub, None)
    await second._evaluate_daily_halt()
    assert len([c for c in pubsub.publish.await_args_list if c.args[0] == 'notifications']) == 1
    await actor._cache.save_settings(GlobalRiskSettings(.05, 3, 2, 1), broker_account_id='logical')
    await actor._load_account_settings()
    await second._load_account_settings()
    notices = [c.args[1] for c in pubsub.publish.await_args_list if c.args[0] == 'notifications']
    assert len(notices) == 2
    assert notices[1]['metadata']['event'] == 'ACCOUNT_RISK_SETTINGS_RESTORED'


@pytest.mark.asyncio
async def test_notification_failure_is_throttled_and_does_not_change_halts_or_raise():
    actor, manager, pubsub = runtime()
    manager.client.values['risk:broker_account:settings:logical'] = '{}'
    await actor._cache.bind_scope(adapter_id='ibkr_paper', account='SYNTHETIC', broker_account_id='logical')
    pubsub.publish.side_effect = ConnectionError('synthetic notification unavailable')
    await actor._evaluate_daily_halt()
    await actor._evaluate_daily_halt()
    assert pubsub.publish.await_count == 1
    assert not await actor._cache.is_daily_halt()
    assert (await actor.describe_halt_status(broker_account_id='logical'))['evaluation_status'] == 'NOT_EVALUATED'


@pytest.mark.asyncio
async def test_settings_page_returns_persisted_defaults_and_allows_partial_save(monkeypatch):
    actor, manager, _ = runtime()
    await actor._cache.bind_scope(adapter_id='ibkr_paper', account='SYNTHETIC', broker_account_id='logical')
    old = json.dumps({**POLICY, 'max_drawdown_ratio': .03, 'unexpected_secret': 'must-not-echo'})
    manager.client.values['risk:account:settings:ibkr_paper'] = old
    monkeypatch.setattr(routes, '_get_cache', lambda request: GlobalRiskCache(manager))
    result = await routes.get_global_settings(SimpleNamespace(), broker_account_id='logical')
    assert result['settings'] == result['defaults'] == POLICY
    assert json.loads(manager.client.values['risk:broker_account:settings:logical']) == POLICY
    saved = await routes.update_global_settings(SimpleNamespace(), {'halt_duration_days': 2}, broker_account_id='logical')
    assert saved['settings'] == {**POLICY, 'halt_duration_days': 2}
    assert manager.client.values['risk:account:settings:ibkr_paper'] == old
    assert not await actor._cache.is_daily_halt()


@pytest.mark.asyncio
@pytest.mark.parametrize('record,field', [({'max_drawdown_ratio': .05}, 'max_loss_streak_trades'), ({**POLICY, 'max_drawdown_ratio': 'broken'}, 'max_drawdown_ratio')])
async def test_invalid_or_incomplete_account_policy_has_specific_fields_not_defaults(record, field):
    actor, manager, _ = runtime()
    await actor._cache.bind_scope(adapter_id='ibkr_paper', account='SYNTHETIC', broker_account_id='logical')
    manager.client.values['risk:broker_account:settings:logical'] = json.dumps(record)
    assert await actor._cache.load_settings() is None
    assert field in actor._cache.settings_problem['fields']
    await actor._evaluate_daily_halt()
    assert not await actor._cache.is_daily_halt()


@pytest.mark.asyncio
async def test_account_override_and_cross_adapter_isolation_without_legacy_writes():
    actor, manager, _ = runtime()
    cache = actor._cache
    with pytest.raises(ValueError, match='broker_account_id'):
        await cache.save_settings(GlobalRiskSettings(.03, 3, 2, 1), adapter_id='unbound')
    await cache.bind_scope(adapter_id='ibkr_paper', account='A', broker_account_id='a')
    await cache.save_settings(GlobalRiskSettings(.07, 4, 3, 2), broker_account_id='a')
    active = await cache.bind_scope(adapter_id='alpaca_paper', account='B', broker_account_id='b')
    before = dict(manager.client.values)
    assert (await cache.load_settings(broker_account_id='a')).max_drawdown_ratio == .07
    assert asdict(await cache.load_settings(broker_account_id='b')) == POLICY
    assert asdict(await cache.load_settings(broker_account_id='unknown')) == POLICY
    assert await cache.active_scope() == active
    for key, value in before.items():
        assert manager.client.values[key] == value
    assert not any(key.startswith('risk:account:settings:') for key in manager.client.values)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["single_trade_max_loss", "daily_max_loss", "weekend_force_close"])
async def test_absent_optional_policy_fields_are_not_implicit_null_or_false(field):
    actor, manager, _ = runtime()
    record = dict(POLICY)
    record.pop(field)
    manager.client.values["risk:broker_account:settings:logical"] = json.dumps(record)
    await actor._update_drawdown_from_account_snapshot(snapshot("SYNTHETIC", 10000))
    assert await actor._cache.load_settings() is None
    assert actor._cache.settings_problem == {"reason": "invalid", "fields": [field]}


@pytest.mark.asyncio
async def test_invalid_document_and_unknown_keys_do_not_leak_raw_names():
    actor, manager, _ = runtime()
    await actor._cache.bind_scope(adapter_id="ibkr_paper", account="SYNTHETIC", broker_account_id="logical")
    for record in [[], {**POLICY, "private-value-as-key": "secret"}]:
        manager.client.values["risk:broker_account:settings:logical"] = json.dumps(record)
        assert await actor._cache.load_settings() is None
        assert actor._cache.settings_problem == {"reason": "invalid", "fields": ["document"]}


@pytest.mark.asyncio
async def test_concurrent_first_reads_persist_one_policy_without_scope_or_history_changes():
    actor, manager, _ = runtime()
    scope = await actor._cache.bind_scope(adapter_id='ibkr_paper', account='A', broker_account_id='a')
    await actor._cache.set_day_peak_equity(12345)
    readers = [GlobalRiskCache(manager) for _ in range(8)]
    results = await asyncio.gather(*(reader.load_settings(broker_account_id='a') for reader in readers))
    assert all(asdict(value) == POLICY for value in results)
    assert await actor._cache.active_scope() == scope
    assert await actor._cache.get_day_peak_equity() == 12345
    assert json.loads(manager.client.values['risk:broker_account:settings:a']) == POLICY
    assert set(k for k in manager.client.values if k.startswith('risk:broker_account:settings:')) == {'risk:broker_account:settings:a'}


@pytest.mark.asyncio
async def test_first_use_does_not_overwrite_a_concurrent_explicit_save():
    actor, manager, _ = runtime()
    custom = {**POLICY, 'max_drawdown_ratio': .08, 'daily_max_loss': 700}
    key = 'risk:broker_account:settings:logical'
    original_set = manager.client.set
    async def racing_set(name, value, **kwargs):
        if name == key and kwargs.get('nx'):
            manager.client.values[key] = json.dumps(custom)
        return await original_set(name, value, **kwargs)
    manager.client.set = racing_set
    result = await actor._cache.load_settings(broker_account_id='logical')
    assert asdict(result) == custom
    assert json.loads(manager.client.values[key]) == custom


@pytest.mark.asyncio
async def test_unbound_runtime_does_not_create_an_account_policy():
    actor, manager, _ = runtime()
    assert await actor._cache.load_settings() is None
    assert not any(k.startswith('risk:broker_account:settings:') for k in manager.client.values)


@pytest.mark.asyncio
async def test_settings_http_first_open_succeeds_and_matches_persisted_runtime_policy():
    import httpx
    from fastapi import FastAPI

    actor, manager, _ = runtime()
    await actor._cache.bind_scope(adapter_id='ibkr_paper', account='SYNTHETIC', broker_account_id='logical')
    app = FastAPI()
    app.state.redis_manager = manager
    app.state.global_runtime = actor
    app.include_router(routes.router)
    params = {'broker_account_id': 'logical'}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://risk') as client:
        response = await client.get('/risk/global-settings', params=params)
        assert response.status_code == 200
        assert response.json()['settings'] == response.json()['defaults'] == POLICY
        assert json.loads(manager.client.values['risk:broker_account:settings:logical']) == POLICY
        diagnostics = (await client.get('/risk/global-halt/diagnostics', params=params)).json()
        assert diagnostics['settings_status'] == 'CONFIGURED'
        assert diagnostics['thresholds']['max_drawdown_ratio'] == POLICY['max_drawdown_ratio']
        saved = await client.post('/risk/global-settings', params=params, json={'max_drawdown_ratio': .07})
        assert saved.status_code == 200
        reopened = await client.get('/risk/global-settings', params=params)
        assert reopened.status_code == 200
        assert reopened.json()['settings']['max_drawdown_ratio'] == .07
        assert json.loads(manager.client.values['risk:broker_account:settings:logical'])['max_drawdown_ratio'] == .07
