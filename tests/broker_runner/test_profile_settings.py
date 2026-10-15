from __future__ import annotations

import pytest

from src.broker_runner.profile_models import AdapterProfileError
from src.broker_runner.profile_settings import profile_settings
from src.broker_runner.settings import BrokerRunnerSettings
from ati_shared_sdk.common.execution_templates import RISK_TOPSTEP_50K


def test_legacy_mode_ignores_incomplete_registry_variables() -> None:
    settings = BrokerRunnerSettings.from_env(
        {
            "BROKER_RUNNER_PROFILE_REGISTRY_ENABLED": "false",
            "BROKER_RUNNER_ENABLED_ADAPTERS": "bad id",
        }
    )

    assert settings.profile_registry_enabled is False
    assert settings.enabled_adapter_ids == ()
    assert settings.default_adapter_id is None


def test_registry_mode_requires_enabled_and_default_profiles() -> None:
    with pytest.raises(AdapterProfileError) as exc_info:
        BrokerRunnerSettings.from_env(
            {"BROKER_RUNNER_PROFILE_REGISTRY_ENABLED": "true"}
        )

    assert exc_info.value.code == "broker_enabled_profiles_missing"


def test_registry_mode_rejects_default_outside_enabled_set() -> None:
    with pytest.raises(AdapterProfileError) as exc_info:
        BrokerRunnerSettings.from_env(
            {
                "BROKER_RUNNER_PROFILE_REGISTRY_ENABLED": "true",
                "BROKER_RUNNER_ENABLED_ADAPTERS": "sim",
                "BROKER_RUNNER_DEFAULT_ADAPTER_ID": "ibkr_paper",
            }
        )

    assert exc_info.value.code == "broker_default_profile_not_enabled"


def test_profile_settings_are_namespace_isolated() -> None:
    env = {
        "BROKER_RUNNER_SIM_ACCOUNT": "SIM-TEST",
        "BROKER_RUNNER_IB_GATEWAY_HOST": "ib-gateway",
        "BROKER_RUNNER_IB_GATEWAY_PORT": "4004",
        "BROKER_RUNNER_IB_CLIENT_ID": "41",
    }

    sim = profile_settings("sim", env)
    ib = profile_settings("ibkr_paper", env)

    assert sim["account"] == "SIM-TEST"
    assert not any(str(key).startswith("ib_") for key in sim)
    assert ib["ib_gateway_host"] == "ib-gateway"
    assert "account" not in ib


def test_ib_environment_and_account_follow_user_configuration():
    from src.broker_runner.profile_registry import AdapterProfileRegistry
    env = {'BROKER_RUNNER_IB_ENVIRONMENT': 'LIVE', 'BROKER_RUNNER_IB_ACCOUNT': 'U-FIXTURE',
        'BROKER_RUNNER_IB_GATEWAY_HOST': 'fixture-gateway', 'BROKER_RUNNER_IB_GATEWAY_PORT': '14004'}
    settings = profile_settings('ibkr_paper', env)
    assert settings['ib_environment'] == 'live' and settings['ib_account'] == 'U-FIXTURE'
    assert settings['ib_gateway_port'] == 14004
    registry = AdapterProfileRegistry(('ibkr_paper',), env, discovered={})
    assert registry.state('ibkr_paper').definition.environment == 'LIVE'
    assert profile_settings('ibkr_paper', {})['ib_environment'] == 'paper'
    assert profile_settings('ibkr_paper', {'BROKER_RUNNER_IB_ENVIRONMENT': 'live'}).get('ib_account') is None
    assert profile_settings('ibkr_paper', {'BROKER_RUNNER_IB_ENVIRONMENT': 'live','BROKER_RUNNER_IB_ACCOUNT':'DU-FIXTURE'})['ib_account']=='DU-FIXTURE'
    inactive = AdapterProfileRegistry(('sim', 'ibkr_paper'), {'BROKER_RUNNER_IB_ENVIRONMENT': 'auto'}, discovered={})
    assert inactive.state('ibkr_paper').configuration_status == 'invalid'
    assert inactive.state('sim').configuration_status == 'valid'


@pytest.mark.parametrize('environment', ['paper', 'live'])
def test_alpaca_registry_passes_selected_environment_and_option_feed_to_native_adapter(environment):
    from src.broker_runner.profile_registry import AdapterProfileRegistry
    env = dict(BROKER_RUNNER_ALPACA_ENVIRONMENT=environment, BROKER_RUNNER_ALPACA_API_KEY_ID='fixture-key',
        BROKER_RUNNER_ALPACA_SECRET_KEY='fixture-secret', BROKER_RUNNER_ALPACA_OPTIONS_FEED='indicative',
        BROKER_ASSET_CAPABILITY_GATE_ENABLED='true')
    registry = AdapterProfileRegistry(('alpaca_paper',), env,
        discovered={'alpaca_paper':'algo_trader_broker_adapter_alpaca_paper:create_adapter'})
    adapter = registry.load('alpaca_paper')
    assert registry.state('alpaca_paper').definition.environment == environment.upper()
    assert adapter.manifest().environment == environment.upper()
    assert adapter._settings.options_feed == 'INDICATIVE'
    assert adapter._settings.trading_base_url == ('https://paper-api.alpaca.markets' if environment=='paper' else 'https://api.alpaca.markets')


def test_registry_mode_rejects_invalid_ib_numeric_configuration() -> None:
    with pytest.raises(AdapterProfileError) as exc_info:
        profile_settings(
            "ibkr_paper",
            {"BROKER_RUNNER_IB_GATEWAY_PORT": "not-a-port"},
        )

    assert exc_info.value.code == "broker_profile_configuration_invalid"


def test_alpaca_profile_settings_are_strict_namespaced_and_complete() -> None:
    settings = profile_settings(
        "alpaca_paper",
        {
            "BROKER_RUNNER_ALPACA_API_KEY_ID": "paper-key",
            "BROKER_RUNNER_ALPACA_SECRET_KEY": "paper-secret",
            "BROKER_RUNNER_ALPACA_DATA_FEED": "SIP",
            "BROKER_RUNNER_ALPACA_REQUEST_TIMEOUT_SECONDS": "10",
            "BROKER_RUNNER_ALPACA_RECONCILE_LOOKBACK_HOURS": "24",
            "BROKER_RUNNER_ALPACA_MAX_CONCURRENCY": "4",
            "BROKER_RUNNER_ALPACA_STREAM_QUEUE_SIZE": "256",
            "BROKER_RUNNER_IB_GATEWAY_HOST": "must-not-leak",
        },
    )

    assert settings == {
        "alpaca_environment": "paper",
        "alpaca_options_feed": None,
        "alpaca_api_key_id": "paper-key",
        "alpaca_secret_key": "paper-secret",
        "alpaca_data_feed": "sip",
        "alpaca_request_timeout_seconds": 10.0,
        "alpaca_reconcile_lookback_hours": 24,
        "alpaca_max_concurrency": 4,
        "alpaca_stream_queue_size": 256,
    }


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"BROKER_RUNNER_ALPACA_API_KEY_ID": "key"},
        {
            "BROKER_RUNNER_ALPACA_API_KEY_ID": "key",
            "BROKER_RUNNER_ALPACA_SECRET_KEY": "secret",
            "BROKER_RUNNER_ALPACA_DATA_FEED": "auto",
        },
        {
            "BROKER_RUNNER_ALPACA_API_KEY_ID": "key",
            "BROKER_RUNNER_ALPACA_SECRET_KEY": "secret",
            "BROKER_RUNNER_ALPACA_REQUEST_TIMEOUT_SECONDS": "0",
        },
    ],
)
def test_alpaca_profile_rejects_incomplete_or_fallback_configuration(env) -> None:
    with pytest.raises(AdapterProfileError) as exc_info:
        profile_settings("alpaca_paper", env)

    assert exc_info.value.code == "broker_profile_configuration_invalid"


def test_ccxt_crypto_profile_uses_okx_demo_credentials_without_feature_gates() -> None:
    settings = profile_settings(
        "ccxt_crypto",
        {
            "BROKER_RUNNER_CCXT_CRYPTO_API_KEY": "key",
            "BROKER_RUNNER_CCXT_CRYPTO_SECRET": "secret",
            "BROKER_RUNNER_CCXT_CRYPTO_PASSPHRASE": "passphrase",
        },
    )

    assert settings["exchange_id"] == "okx"
    assert settings["sandbox"] is True
    assert settings["live"] is False
    assert settings["allowed_symbols"] == ("BTC/USDT", "ETH/USDT")
    assert settings["execution_target_id"] == "okx-spot-demo-paper-1"
    assert settings["market_data_target_id"] == "okx-spot-demo-market-1"
    assert settings["api_key"] == "key"
    assert settings["secret"] == "secret"
    assert settings["passphrase"] == "passphrase"
    assert settings["perpetual_enabled"] is True


def test_ccxt_crypto_profile_requires_okx_demo_credential_triplet() -> None:
    with pytest.raises(AdapterProfileError) as exc_info:
        profile_settings(
            "ccxt_crypto",
            {
                "BROKER_RUNNER_CCXT_CRYPTO_API_KEY": "key",
                "BROKER_RUNNER_CCXT_CRYPTO_SECRET": "secret",
            },
        )

    assert exc_info.value.code == "broker_profile_configuration_invalid"


@pytest.mark.parametrize(
    "env",
    [
        {"BROKER_RUNNER_CCXT_CRYPTO_EXCHANGE_ID": "binance"},
        {"BROKER_RUNNER_CCXT_CRYPTO_SANDBOX": "false"},
        {"BROKER_RUNNER_CCXT_CRYPTO_LIVE": "true"},
        {"BROKER_RUNNER_CCXT_CRYPTO_ALLOWED_SYMBOLS": "SOL/USDT"},
    ],
)
def test_ccxt_crypto_rejects_unsafe_or_unreviewed_configuration(env) -> None:
    with pytest.raises(AdapterProfileError) as exc_info:
        profile_settings("ccxt_crypto", env)

    assert exc_info.value.code == "broker_profile_configuration_invalid"


def test_ccxt_profile_contains_fixed_phase5_perpetual_context() -> None:
    settings = profile_settings(
        "ccxt_crypto",
        {
            "BROKER_RUNNER_CCXT_CRYPTO_API_KEY": "key",
            "BROKER_RUNNER_CCXT_CRYPTO_SECRET": "secret",
            "BROKER_RUNNER_CCXT_CRYPTO_PASSPHRASE": "passphrase",
        },
    )

    assert settings["perpetual_allowed_symbols"] == (
        "BTC/USDT:USDT",
        "ETH/USDT:USDT",
    )
    assert settings["perpetual_position_mode"] == "ONE_WAY"
    assert settings["perpetual_margin_mode"] == "ISOLATED"
    assert settings["perpetual_fixed_leverage"] == 2
    assert settings["perpetual_execution_target_id"] == "okx-perpetual-demo-paper-1"
    assert settings["perpetual_market_data_target_id"] == "okx-perpetual-demo-market-1"


@pytest.mark.parametrize(
    "name,value",
    [
        ("POSITION_MODE", "HEDGE"),
        ("MARGIN_MODE", "CROSS"),
        ("FIXED_LEVERAGE", "1"),
        ("ALLOWED_SYMBOLS", "SOL/USDT:USDT"),
    ],
)
def test_ccxt_perpetual_profile_rejects_policy_drift(name: str, value: str) -> None:
    env = {
        "BROKER_RUNNER_CCXT_CRYPTO_API_KEY": "key",
        "BROKER_RUNNER_CCXT_CRYPTO_SECRET": "secret",
        "BROKER_RUNNER_CCXT_CRYPTO_PASSPHRASE": "passphrase",
        f"BROKER_RUNNER_CCXT_CRYPTO_PERPETUAL_{name}": value,
    }
    with pytest.raises(AdapterProfileError):
        profile_settings("ccxt_crypto", env)


def test_projectx_topstep_defaults_to_isolated_dry_run_settings() -> None:
    settings = profile_settings("projectx_topstep", {})

    assert settings == {
        "execution_mode": "dry_run",
        "market_data_mode": "local",
        "account": "TOPSTEP-DRYRUN-50K",
        "currency": "USD",
        "initial_cash": 50_000.0,
        "fee_profile_id": "fee_profile.topstepx_index_futures.2026_08_02",
        "allowed_roots": ("ES", "MES", "NQ", "MNQ", "RTY", "M2K", "YM", "MYM"),
        "state_path": "logs/projectx_topstep/dry_run_state.json",
        "slippage_bps": 0.0,
        "seed": 20260721,
    }


@pytest.mark.parametrize("mode", ["read_only", "provider_api"])
def test_projectx_provider_modes_require_explicit_credentials(mode: str) -> None:
    with pytest.raises(AdapterProfileError) as exc_info:
        profile_settings(
            "projectx_topstep",
            {"BROKER_RUNNER_PROJECTX_EXECUTION_MODE": mode},
        )

    assert exc_info.value.code == "broker_profile_configuration_invalid"


def test_projectx_read_only_settings_are_explicit_and_complete() -> None:
    settings = profile_settings(
        "projectx_topstep",
        {
            "BROKER_RUNNER_PROJECTX_EXECUTION_MODE": "read_only",
            "BROKER_RUNNER_PROJECTX_ACCOUNT": "TOPSTEP-123",
            "BROKER_RUNNER_PROJECTX_API_BASE_URL": "https://api.topstepx.test",
            "BROKER_RUNNER_PROJECTX_RTC_BASE_URL": "https://rtc.topstepx.test",
            "BROKER_RUNNER_PROJECTX_USERNAME": "user-1",
            "BROKER_RUNNER_PROJECTX_API_KEY": "secret",
            "BROKER_RUNNER_PROJECTX_ACTIVE_CONTRACT_ID": "CON.F.US.MNQ.U26",
            "BROKER_RUNNER_PROJECTX_LIVE": "false",
        },
    )

    assert settings["execution_mode"] == "read_only"
    assert settings["market_data_mode"] == "provider_read_only"
    assert settings["account"] == "TOPSTEP-123"
    assert settings["username"] == "user-1"
    assert settings["api_key"] == "secret"
    assert settings["active_contract_id"] == "CON.F.US.MNQ.U26"
    assert settings["live"] is False


@pytest.mark.parametrize("value", ["sim", "auto", "true", "dry-run"])
def test_projectx_rejects_implicit_or_ambiguous_execution_modes(value: str) -> None:
    with pytest.raises(AdapterProfileError) as exc_info:
        profile_settings(
            "projectx_topstep",
            {"BROKER_RUNNER_PROJECTX_EXECUTION_MODE": value},
        )

    assert exc_info.value.code == "broker_profile_configuration_invalid"


def test_projectx_rejects_instrument_outside_template_allowlist() -> None:
    with pytest.raises(AdapterProfileError) as exc_info:
        profile_settings(
            "projectx_topstep",
            {"BROKER_RUNNER_PROJECTX_ALLOWED_ROOTS": "MNQ,QQQ"},
        )

    assert exc_info.value.code == "broker_profile_configuration_invalid"


@pytest.mark.parametrize(
    ("execution_mode", "market_data_mode"),
    [("read_only", "local")],
)
def test_projectx_rejects_execution_and_market_data_mode_mismatch(
    execution_mode: str, market_data_mode: str
) -> None:
    with pytest.raises(AdapterProfileError) as exc_info:
        profile_settings(
            "projectx_topstep",
            {
                "BROKER_RUNNER_PROJECTX_EXECUTION_MODE": execution_mode,
                "BROKER_RUNNER_PROJECTX_MARKET_DATA_MODE": market_data_mode,
            },
        )

    assert exc_info.value.code == "broker_profile_configuration_invalid"


def test_projectx_dry_run_accepts_provider_read_only_market_data_without_account() -> None:
    settings = profile_settings(
        "projectx_topstep",
        {
            "BROKER_RUNNER_PROJECTX_EXECUTION_MODE": "dry_run",
            "BROKER_RUNNER_PROJECTX_MARKET_DATA_MODE": "provider_read_only",
            "BROKER_RUNNER_PROJECTX_ALLOWED_ROOTS": "MNQ",
            "BROKER_RUNNER_PROJECTX_API_BASE_URL": "https://api.topstepx.test",
            "BROKER_RUNNER_PROJECTX_USERNAME": "user-1",
            "BROKER_RUNNER_PROJECTX_API_KEY": "secret",
        },
    )

    assert settings["execution_mode"] == "dry_run"
    assert settings["market_data_mode"] == "provider_read_only"
    assert settings["account"] == "TOPSTEP-DRYRUN-50K"
    assert settings["allowed_roots"] == ("MNQ",)


def test_projectx_provider_api_requires_full_explicit_local_activation_scope() -> None:
    settings = profile_settings(
        "projectx_topstep",
        {
            "BROKER_RUNNER_PROJECTX_EXECUTION_MODE": "provider_api",
            "BROKER_RUNNER_PROJECTX_ACCOUNT": "TOPSTEP-123",
            "BROKER_RUNNER_PROJECTX_API_BASE_URL": "https://api.topstepx.test",
            "BROKER_RUNNER_PROJECTX_USERNAME": "user-1",
            "BROKER_RUNNER_PROJECTX_API_KEY": "secret",
            "BROKER_RUNNER_PROJECTX_ACTIVE_CONTRACT_ID": "CON.F.US.MNQ.U26",
            "BROKER_RUNNER_PROJECTX_PROVIDER_API_ACTIVATION_ENABLED": "true",
            "BROKER_RUNNER_PROJECTX_LOCAL_PERSONAL_DEVICE_ATTESTED": "true",
            "BROKER_RUNNER_PROJECTX_REMOTE_EXECUTION": "false",
            "BROKER_RUNNER_PROJECTX_LOCAL_DEVICE_ID": "mac-mini-local-1",
            "BROKER_RUNNER_PROJECTX_TEMPLATE_HASH": str(RISK_TOPSTEP_50K.template_hash),
            "BROKER_RUNNER_PROJECTX_PROVIDER_EQUITY_FLOOR": "48000",
        },
    )

    assert settings["execution_mode"] == "provider_api"
    assert settings["provider_api_activation_enabled"] is True
    assert settings["local_personal_device_attested"] is True
    assert settings["confirmed_account"] == "TOPSTEP-123"
    assert settings["provider_equity_floor"] == 48000


def test_projectx_provider_api_rejects_remote_or_incomplete_activation() -> None:
    with pytest.raises(AdapterProfileError) as exc_info:
        profile_settings(
            "projectx_topstep",
            {
                "BROKER_RUNNER_PROJECTX_EXECUTION_MODE": "provider_api",
                "BROKER_RUNNER_PROJECTX_ACCOUNT": "TOPSTEP-123",
                "BROKER_RUNNER_PROJECTX_API_BASE_URL": "https://api.topstepx.test",
                "BROKER_RUNNER_PROJECTX_USERNAME": "user-1",
                "BROKER_RUNNER_PROJECTX_API_KEY": "secret",
                "BROKER_RUNNER_PROJECTX_ACTIVE_CONTRACT_ID": "CON.F.US.MNQ.U26",
                "BROKER_RUNNER_PROJECTX_PROVIDER_API_ACTIVATION_ENABLED": "true",
                "BROKER_RUNNER_PROJECTX_LOCAL_PERSONAL_DEVICE_ATTESTED": "true",
                "BROKER_RUNNER_PROJECTX_REMOTE_EXECUTION": "true",
                "BROKER_RUNNER_PROJECTX_LOCAL_DEVICE_ID": "remote-host",
                "BROKER_RUNNER_PROJECTX_TEMPLATE_HASH": str(RISK_TOPSTEP_50K.template_hash),
                "BROKER_RUNNER_PROJECTX_PROVIDER_EQUITY_FLOOR": "48000",
            },
        )

    assert exc_info.value.code == "broker_profile_configuration_invalid"
