"""BUG-350: missing account policy warns, never substitutes or blocks entry."""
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


def runtime():
    manager = Manager()
    pubsub = SimpleNamespace(publish=AsyncMock())
    actor = GlobalRiskRuntime(RiskServiceSettings(), manager, pubsub, None)
    return actor, manager, pubsub


@pytest.mark.asyncio
async def test_no_legacy_global_adapter_or_default_policy_is_an_effective_source():
    actor, manager, _ = runtime()
    manager.client.values['risk:account:settings:ibkr_paper'] = json.dumps({**POLICY, 'max_drawdown_ratio': .03})
    manager.client.values['risk:global:settings'] = json.dumps({**POLICY, 'max_drawdown_ratio': .01})
    await actor._update_drawdown_from_account_snapshot(snapshot('SYNTHETIC', 10000))
    await actor._update_drawdown_from_account_snapshot(snapshot('SYNTHETIC', 9000))
    assert await actor._cache.load_settings() is None
    assert await actor._cache.load_settings(broker_account_id='logical') is None
    assert not await actor._cache.is_daily_halt()
    assert await actor._cache.get_halt_until() is None
    result = await actor.describe_halt_status(broker_account_id='logical')
    assert result['settings_status'] == 'ACCOUNT_RISK_SETTINGS_REQUIRED'
    assert result['evaluation_status'] == 'NOT_EVALUATED'
    assert all(value is None for value in result['thresholds'].values())
    assert all(value is None for value in result['triggers'].values())
    parsed = GlobalRiskHaltDiagnosticsResponse.model_validate(result)
    assert parsed.thresholds.max_drawdown_ratio is None
    assert parsed.triggers.drawdown is None
    assert not parsed.daily_halt and not parsed.halt_active


@pytest.mark.asyncio
async def test_missing_config_neither_clears_halt_nor_rewrites_historical_trigger():
    actor, manager, _ = runtime()
    await actor._cache.save_settings(GlobalRiskSettings(.03, 3, 2, 1), broker_account_id='logical')
    await actor._update_drawdown_from_account_snapshot(snapshot('SYNTHETIC', 10000))
    await actor._update_drawdown_from_account_snapshot(snapshot('SYNTHETIC', 9600))
    assert await actor._cache.is_daily_halt()
    historical = await actor._cache.load_halt_snapshot()
    manager.client.values.pop('risk:broker_account:settings:logical')
    until = datetime(2099, 1, 1, tzinfo=timezone.utc)
    await actor._cache.set_halt_until(until)
    await actor._evaluate_daily_halt()
    await actor._evaluate_loss_streak_days('2098-12-31')
    assert await actor._cache.is_daily_halt()
    assert datetime.fromisoformat(await actor._cache.get_halt_until()) == until
    assert await actor._cache.load_halt_snapshot() == historical
    result = await actor.describe_halt_status(broker_account_id='logical')
    assert result['triggers']['drawdown'] is None
    assert result['trigger_snapshot']['thresholds']['max_drawdown_ratio'] == .03
    assert result['trigger_snapshot']['triggers']['drawdown'] is True
    assert result['halt_active'] is True
    GlobalRiskHaltDiagnosticsResponse.model_validate(result)


@pytest.mark.asyncio
async def test_warning_deduplicates_across_timers_and_restart_and_recovers_once():
    actor, manager, pubsub = runtime()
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
    actor, _, pubsub = runtime()
    await actor._cache.bind_scope(adapter_id='ibkr_paper', account='SYNTHETIC', broker_account_id='logical')
    pubsub.publish.side_effect = ConnectionError('synthetic notification unavailable')
    await actor._evaluate_daily_halt()
    await actor._evaluate_daily_halt()
    assert pubsub.publish.await_count == 1
    assert not await actor._cache.is_daily_halt()
    assert (await actor.describe_halt_status(broker_account_id='logical'))['evaluation_status'] == 'NOT_EVALUATED'


@pytest.mark.asyncio
async def test_settings_page_requires_complete_explicit_save_and_preserves_old_records(monkeypatch):
    actor, manager, _ = runtime()
    await actor._cache.bind_scope(adapter_id='ibkr_paper', account='SYNTHETIC', broker_account_id='logical')
    old = json.dumps({**POLICY, 'max_drawdown_ratio': .03, 'unexpected_secret': 'must-not-echo'})
    manager.client.values['risk:account:settings:ibkr_paper'] = old
    monkeypatch.setattr(routes, '_get_cache', lambda request: GlobalRiskCache(manager))
    before = dict(manager.client.values)
    with pytest.raises(HTTPException) as exc:
        await routes.get_global_settings(SimpleNamespace(), broker_account_id='logical')
    assert exc.value.status_code == 409
    assert exc.value.detail.startswith('ACCOUNT_RISK_SETTINGS_REQUIRED')
    assert '0.03' in exc.value.detail and 'must-not-echo' not in exc.value.detail
    assert manager.client.values == before
    with pytest.raises(HTTPException):
        await routes.update_global_settings(SimpleNamespace(), {'halt_duration_days': 2}, broker_account_id='logical')
    result = await routes.update_global_settings(SimpleNamespace(), POLICY, broker_account_id='logical')
    assert result['settings']['max_drawdown_ratio'] == .05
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
    assert await cache.load_settings(broker_account_id='b') is None
    assert await cache.load_settings(broker_account_id='unknown') is None
    assert await cache.active_scope() == active
    assert manager.client.values == before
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
