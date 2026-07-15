from __future__ import annotations

import pytest

from src.broker_runner.profile_models import AdapterProfileError
from src.broker_runner.profile_settings import profile_settings
from src.broker_runner.settings import BrokerRunnerSettings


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


def test_registry_mode_rejects_invalid_ib_numeric_configuration() -> None:
    with pytest.raises(AdapterProfileError) as exc_info:
        profile_settings(
            "ibkr_paper",
            {"BROKER_RUNNER_IB_GATEWAY_PORT": "not-a-port"},
        )

    assert exc_info.value.code == "broker_profile_configuration_invalid"
