"""Synthetic credential identities never connect, establish, or expose secrets."""

import json
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from algo_trader_broker_adapter_alpaca_paper.adapter import AlpacaPaperAdapter
from algo_trader_broker_adapter_alpaca_paper.stream_identity import option_stream_identities
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.broker_runner.options_context import RunnerOptionContext
from src.broker_runner.stream_diagnostics import option_stream_diagnostics


TARGET = ExecutionTarget(account_id='test-account', broker='ALPACA', environment='PAPER',
    profile_id='test-profile', expected_generation=48)


@pytest.mark.parametrize('key', ['EXAMPLE_API_KEY_ID', 'synthetic-雪-"-\\-\n'])
def test_identity_matches_cloud_jcs_without_reading_secret_or_backend(key):
    class Settings:
        api_key_id = key
        options_feed = 'INDICATIVE'

        @property
        def secret_key(self):
            raise AssertionError('The identity must not read the secret')

    adapter = AlpacaPaperAdapter.__new__(AlpacaPaperAdapter)
    adapter._settings = Settings()
    rows = adapter.option_stream_identities()
    assert [row['stream_identity'] for row in rows] == [digest([key, feed]) for feed in ('indicative', 'opra')]
    assert [row['configured'] for row in rows] == [True, False]
    assert all(row['provider_endpoint'] == 'ALPACA_OPTIONS_V1BETA1' for row in rows)
    assert key not in json.dumps(rows, ensure_ascii=False)
    if key == 'EXAMPLE_API_KEY_ID':
        assert rows[0]['stream_identity'] == '2f1df4d5b296487cb34707e1f4e912142e047e9bc2a1d690b337185bdf156e99'
        assert rows[1]['stream_identity'] == '08637a01ee22d9330490460af3f25ff8f6a1c82c8da53deff8cafdb909b48c8e'


def test_feed_setting_changes_only_configured_flag_and_key_changes_identity():
    one = option_stream_identities(N(api_key_id='synthetic-one', options_feed=None))
    opra = option_stream_identities(N(api_key_id='synthetic-one', options_feed='OPRA'))
    other = option_stream_identities(N(api_key_id='synthetic-two', options_feed=None))
    assert [r['stream_identity'] for r in one] == [r['stream_identity'] for r in opra]
    assert [r['configured'] for r in opra] == [False, True]
    assert [r['stream_identity'] for r in one] != [r['stream_identity'] for r in other]


@pytest.mark.asyncio
async def test_diagnostics_allowlist_adapter_fields_and_validate_existing_context_only():
    rows = option_stream_identities(N(api_key_id='synthetic-key', options_feed='INDICATIVE'))
    rows[0]['secret_key'] = 'must-not-leak'
    active = N(option_stream_identities=lambda: rows)
    context = RunnerOptionContext.__new__(RunnerOptionContext)
    context._bound = (object(), TARGET, 'native-account-must-not-leak')
    context._bound_adapter = active
    context.guard = AsyncMock(return_value=(active, 'native-account-must-not-leak'))
    context.establish = AsyncMock(side_effect=AssertionError('No establishment on diagnostic reads'))
    result = await option_stream_diagnostics(active, context)
    assert result['execution_target'] == TARGET.model_dump(mode='json')
    assert result['context_status'] == 'CURRENT' and result['context_error'] is None
    assert not result['provider_connection_created'] and not result['entry_authorized']
    assert 'must-not-leak' not in json.dumps(result)
    context.guard.assert_awaited_once_with(context.scope(TARGET))
    context.establish.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['unbound', 'changed'])
async def test_unavailable_context_is_not_established_or_reported_as_current(failure):
    active = N(option_stream_identities=lambda: [])
    context = RunnerOptionContext.__new__(RunnerOptionContext)
    context._bound = None if failure == 'unbound' else (object(), TARGET, 'native')
    context._bound_adapter = active
    context.guard = AsyncMock(side_effect=OptionDomainError(
        'EXECUTION_TARGET_CHANGED', 'private details must not leak', status=409))
    context.establish = AsyncMock()
    result = await option_stream_diagnostics(active, context)
    assert result['execution_target'] is None and result['context_status'] == 'UNAVAILABLE'
    assert result['context_error'] == ('OPTION_CONTEXT_REQUIRED' if failure == 'unbound' else 'EXECUTION_TARGET_CHANGED')
    assert 'private' not in json.dumps(result)
    context.establish.assert_not_awaited()
    assert context.guard.await_count == int(failure == 'changed')


@pytest.mark.asyncio
async def test_invalid_identity_cannot_escape_as_diagnostic_text():
    active = N(option_stream_identities=lambda: [dict(feed='indicative', configured=True,
        provider_endpoint='ALPACA_OPTIONS_V1BETA1', stream_identity='private-key')])
    with pytest.raises(OptionDomainError) as error:
        await option_stream_diagnostics(active, None)
    assert error.value.code == 'STREAM_DIAGNOSTIC_INVALID'
    assert 'private-key' not in str(error.value)


def test_existing_connection_route_keeps_diagnostics_opt_in_with_synthetic_adapter(monkeypatch):
    from fastapi.testclient import TestClient
    from src.broker_adapters.sim import SimBrokerAdapter
    from src.broker_runner.application import create_app
    from src.broker_runner.settings import BrokerRunnerSettings
    from unittest.mock import Mock

    read = Mock(return_value=option_stream_identities(N(api_key_id='synthetic-key', options_feed='INDICATIVE')))
    monkeypatch.setattr(SimBrokerAdapter, 'option_stream_identities', lambda self: read(), raising=False)
    app = create_app(BrokerRunnerSettings(adapter_entrypoint='src.broker_adapters.sim:create_adapter',
        redis_url=None, profile_registry_enabled=False, database_profile_registry_enabled=False,
        service_registry_enabled=False))
    # Only the in-process synthetic adapter starts; no broker or service registry.
    with TestClient(app) as client:
        ordinary = client.get('/broker/connection')
        assert ordinary.status_code == 200 and 'option_stream_diagnostics' not in ordinary.json()
        read.assert_not_called()
        diagnostic = client.get('/broker/connection', params={'include_option_stream_identity': 'true'})
        assert diagnostic.status_code == 200
        result = diagnostic.json()['option_stream_diagnostics']
        assert result['context_status'] == 'UNAVAILABLE' and result['execution_target'] is None
        read.assert_called_once_with()
