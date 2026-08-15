from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.broker_runner.profile_models import AdapterProfileError
from src.broker_runner.profile_registry import AdapterProfileRegistry


def test_registry_contains_only_enabled_profiles() -> None:
    registry = AdapterProfileRegistry(("sim", "ibkr_paper"), {}, discovered={})

    assert registry.profile_ids == ("sim", "ibkr_paper")


def test_registry_exposes_builtin_projectx_topstep_profile() -> None:
    registry = AdapterProfileRegistry(("projectx_topstep",), {}, discovered={})

    state = registry.state("projectx_topstep")
    assert state.installed is True
    assert state.configuration_status == "valid"
    assert state.definition.entrypoint == "src.broker_adapters.projectx_topstep:create_adapter"
    assert state.definition.environment == "PROP_FIRM"


def test_registry_loads_projectx_read_only_without_falling_back_to_dry_run() -> None:
    env = {
        "BROKER_RUNNER_PROJECTX_EXECUTION_MODE": "read_only",
        "BROKER_RUNNER_PROJECTX_ACCOUNT": "TOPSTEP-123",
        "BROKER_RUNNER_PROJECTX_API_BASE_URL": "https://api.topstepx.test",
        "BROKER_RUNNER_PROJECTX_USERNAME": "user-1",
        "BROKER_RUNNER_PROJECTX_API_KEY": "secret",
    }
    registry = AdapterProfileRegistry(("projectx_topstep",), env, discovered={})

    adapter = registry.load("projectx_topstep")

    assert adapter.execution_mode == "read_only"
    assert adapter.manifest().capabilities.native["executionMode"] == "read_only"


def test_invalid_inactive_profile_is_reported_without_blocking_active_profile() -> None:
    registry = AdapterProfileRegistry(
        ("sim", "ibkr_paper"),
        {"BROKER_RUNNER_IB_GATEWAY_PORT": "invalid"},
        discovered={},
    )

    views = registry.views("sim", {"display_name": "Sim", "capabilities": {}})
    ib_view = next(item for item in views if item["profile_id"] == "ibkr_paper")

    assert ib_view["active"] is False
    assert ib_view["configured"] is False
    assert ib_view["configuration_status"] == "invalid"
    assert ib_view["diagnostic_codes"] == ["broker_profile_configuration_invalid"]


def test_registry_knows_uninstalled_alpaca_profile_without_treating_it_as_unknown() -> None:
    registry = AdapterProfileRegistry(("alpaca_paper",), {}, discovered={})

    state = registry.state("alpaca_paper")
    assert state.installed is False
    assert state.configuration_status == "unavailable"
    assert state.diagnostic_codes == ["broker_profile_plugin_unavailable"]


def test_registry_knows_uninstalled_ccxt_crypto_profile() -> None:
    registry = AdapterProfileRegistry(("ccxt_crypto",), {}, discovered={})

    state = registry.state("ccxt_crypto")
    assert state.installed is False
    assert state.configuration_status == "unavailable"
    assert state.definition.environment == "PAPER"


def test_registry_rejects_independent_ccxt_perpetual_profile() -> None:
    with pytest.raises(AdapterProfileError, match="Unknown enabled"):
        AdapterProfileRegistry(
            ("ccxt_crypto_perpetual",),
            {},
            discovered={},
        )


def test_registry_accepts_only_exact_allowlisted_ccxt_crypto_entrypoint() -> None:
    registry = AdapterProfileRegistry(
        ("ccxt_crypto",),
        {
            "BROKER_RUNNER_CCXT_CRYPTO_API_KEY": "key",
            "BROKER_RUNNER_CCXT_CRYPTO_SECRET": "secret",
            "BROKER_RUNNER_CCXT_CRYPTO_PASSPHRASE": "passphrase",
        },
        discovered={
            "ccxt_crypto": "algo_trader_broker_adapter_ccxt_crypto:create_adapter"
        },
    )

    state = registry.state("ccxt_crypto")
    assert state.installed is True
    assert state.configuration_status == "valid"


def test_registry_rejects_spoofed_ccxt_crypto_entrypoint() -> None:
    with pytest.raises(AdapterProfileError) as exc_info:
        AdapterProfileRegistry(
            ("sim",),
            {},
            discovered={"ccxt_crypto": "unreviewed:create_adapter"},
        )

    assert exc_info.value.code == "broker_profile_plugin_invalid"


def test_registry_rejects_unknown_enabled_profile() -> None:
    with pytest.raises(AdapterProfileError) as exc_info:
        AdapterProfileRegistry(("unknown_broker",), {}, discovered={})

    assert exc_info.value.code == "broker_profile_unknown"


def test_registry_rejects_duplicate_builtin_entrypoint() -> None:
    with pytest.raises(AdapterProfileError) as exc_info:
        AdapterProfileRegistry(("sim",), {}, discovered={"sim": "example:create"})

    assert exc_info.value.code == "broker_profile_plugin_duplicate"


def test_registry_ignores_unknown_installed_entrypoint() -> None:
    registry = AdapterProfileRegistry(
        ("sim",),
        {},
        discovered={"unreviewed_broker": "unreviewed:create_adapter"},
    )

    assert registry.profile_ids == ("sim",)


def test_registry_accepts_only_exact_allowlisted_alpaca_entrypoint() -> None:
    env = {
        "BROKER_RUNNER_ALPACA_API_KEY_ID": "test-key",
        "BROKER_RUNNER_ALPACA_SECRET_KEY": "test-secret",
    }
    registry = AdapterProfileRegistry(
        ("alpaca_paper",),
        env,
        discovered={
            "alpaca_paper": "algo_trader_broker_adapter_alpaca_paper:create_adapter"
        },
    )

    state = registry.state("alpaca_paper")
    assert state.installed is True
    assert state.configuration_status == "valid"


def test_registry_refuses_to_activate_alpaca_without_capability_gate(monkeypatch) -> None:
    env = {
        "BROKER_RUNNER_ALPACA_API_KEY_ID": "test-key",
        "BROKER_RUNNER_ALPACA_SECRET_KEY": "test-secret",
    }
    registry = AdapterProfileRegistry(
        ("alpaca_paper",),
        env,
        discovered={
            "alpaca_paper": "algo_trader_broker_adapter_alpaca_paper:create_adapter"
        },
    )
    monkeypatch.setattr(
        "src.broker_runner.profile_registry.load_adapter",
        lambda *_args, **_kwargs: SimpleNamespace(),
    )

    with pytest.raises(AdapterProfileError) as exc_info:
        registry.load("alpaca_paper")

    assert exc_info.value.code == "broker_asset_capability_gate_required"


def test_registry_rejects_spoofed_alpaca_entrypoint() -> None:
    with pytest.raises(AdapterProfileError) as exc_info:
        AdapterProfileRegistry(
            ("sim",),
            {},
            discovered={"alpaca_paper": "unreviewed:create_adapter"},
        )

    assert exc_info.value.code == "broker_profile_plugin_invalid"


def test_ibkr_package_discovery_does_not_replace_default_core_provider() -> None:
    registry = AdapterProfileRegistry(
        ("ibkr_paper",),
        {},
        discovered={"ibkr_paper": "external:create_adapter"},
    )

    state = registry.state("ibkr_paper")
    assert state.definition.source_kind == "builtin"
    assert state.definition.entrypoint == "src.broker_adapters.ibkr_paper:create_adapter"


def test_installed_ibkr_package_does_not_block_sim_only_registry() -> None:
    registry = AdapterProfileRegistry(
        ("sim",),
        {},
        discovered={"ibkr_paper": "external:create_adapter"},
    )

    assert registry.profile_ids == ("sim",)


def test_ibkr_package_provider_must_be_explicitly_selected() -> None:
    registry = AdapterProfileRegistry(
        ("ibkr_paper",),
        {"BROKER_RUNNER_IBKR_PAPER_PROVIDER": "package"},
        discovered={"ibkr_paper": "external:create_adapter"},
    )

    state = registry.state("ibkr_paper")
    assert state.definition.source_kind == "package"
    assert state.definition.entrypoint == "external:create_adapter"


def test_ibkr_package_provider_fails_closed_when_package_is_absent() -> None:
    with pytest.raises(AdapterProfileError) as exc_info:
        AdapterProfileRegistry(
            ("ibkr_paper",),
            {"BROKER_RUNNER_IBKR_PAPER_PROVIDER": "package"},
            discovered={},
        )

    assert exc_info.value.code == "broker_profile_plugin_unavailable"


def test_ibkr_provider_rejects_auto_and_other_implicit_modes() -> None:
    with pytest.raises(AdapterProfileError) as exc_info:
        AdapterProfileRegistry(
            ("ibkr_paper",),
            {"BROKER_RUNNER_IBKR_PAPER_PROVIDER": "auto"},
            discovered={"ibkr_paper": "external:create_adapter"},
        )

    assert exc_info.value.code == "broker_profile_provider_invalid"


def test_registry_rejects_manifest_profile_identity_mismatch(monkeypatch) -> None:
    registry = AdapterProfileRegistry(("sim",), {}, discovered={})
    adapter = SimpleNamespace(
        manifest=lambda: SimpleNamespace(adapter_id="wrong_profile")
    )
    monkeypatch.setattr(
        "src.broker_runner.profile_registry.load_adapter",
        lambda _entrypoint, _settings: adapter,
    )

    with pytest.raises(AdapterProfileError) as exc_info:
        registry.load("sim")

    assert exc_info.value.code == "broker_profile_identity_mismatch"


def test_registry_maps_missing_package_to_stable_diagnostic() -> None:
    registry = AdapterProfileRegistry(
        ("alpaca_paper",),
        {},
        discovered={},
    )

    with pytest.raises(AdapterProfileError) as exc_info:
        registry.load("alpaca_paper")

    assert exc_info.value.code == "broker_profile_plugin_unavailable"


def test_profile_view_does_not_expose_entrypoint_or_configuration_values() -> None:
    registry = AdapterProfileRegistry(("sim",), {}, discovered={})
    views = registry.views(
        "sim",
        {
            "adapter_id": "sim",
            "display_name": "Sim Adapter",
            "environment": "SIMULATED",
            "adapter_version": "1.0.0",
            "protocol_version": "1.0",
            "capabilities": {
                "asset_classes": ["FUT"],
                "native": {"authorization": "must-not-leak"},
            },
        },
    )

    assert views[0]["active"] is True
    assert "entrypoint" not in views[0]
    assert "settings_namespace" not in views[0]
    assert "secret" not in views[0]
    assert "native" not in views[0]["capabilities"]
