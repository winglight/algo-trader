from types import SimpleNamespace as N
import pytest
from src.broker_adapters.options.reference_sources import source_factory
from src.broker_runner.options_references import AdapterReferenceCollectors


def active(provider='ALPACA',key='selected-key',secret='selected-secret',environment='paper'):
    return N(manifest=lambda:N(provider_id=provider),_settings=N(api_key_id=key,secret_key=secret,
        trading_base_url='https://paper-api.alpaca.markets' if environment=='paper' else 'https://api.alpaca.markets'))


@pytest.mark.parametrize('environment',['paper','live'])
def test_active_profile_reference_credentials_override_global_auxiliary_settings(environment):
    cache=object()
    create=source_factory(dict(BROKER_RUNNER_ALPACA_API_KEY_ID='global-key',BROKER_RUNNER_ALPACA_SECRET_KEY='global-secret'))
    selected=create(active(environment=environment),cache)
    assert selected.headers=={'APCA-API-KEY-ID':'selected-key','APCA-API-SECRET-KEY':'selected-secret'}
    assert selected.base==('https://paper-api.alpaca.markets' if environment=='paper' else 'https://api.alpaca.markets')
    assert selected.binding_kind=='ACTIVE_PROFILE' and selected.redis is cache


def test_active_profile_does_not_require_duplicate_global_provider_credentials():
    selected=source_factory({})(active(),object())
    assert selected.headers['APCA-API-KEY-ID']=='selected-key'


@pytest.mark.parametrize('provider',['IBKR','provider-v3'])
def test_separately_configured_local_data_adapter_remains_usable_for_any_execution_provider(provider):
    selected=source_factory(dict(BROKER_RUNNER_ALPACA_API_KEY_ID='local-aux-key',
        BROKER_RUNNER_ALPACA_SECRET_KEY='local-aux-secret',BROKER_RUNNER_ALPACA_ENVIRONMENT='live'))(active(provider),object())
    assert selected.binding_kind=='LOCAL_AUXILIARY_PROFILE'
    assert selected.headers['APCA-API-KEY-ID']=='local-aux-key' and selected.base=='https://api.alpaca.markets'


def test_reference_cache_coalesces_current_profile_and_rebinds_after_credential_rotation():
    cache=object()
    manager=AdapterReferenceCollectors(cache,source_factory({}))
    adapter=active()
    first=manager.for_adapter(adapter)
    assert manager.for_adapter(adapter) is first
    adapter._settings=active(key='rotated-key')._settings
    rotated=manager.for_adapter(adapter)
    assert rotated is not first and rotated.revision!=first.revision
    assert rotated.headers['APCA-API-KEY-ID']=='rotated-key'
