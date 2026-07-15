from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.broker_runner.profile_models import AdapterProfileError
from src.broker_runner.profile_registry import AdapterProfileRegistry


def test_registry_contains_only_enabled_profiles() -> None:
    registry = AdapterProfileRegistry(("sim", "ibkr_paper"), {}, discovered={})

    assert registry.profile_ids == ("sim", "ibkr_paper")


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


def test_registry_rejects_unknown_enabled_profile() -> None:
    with pytest.raises(AdapterProfileError) as exc_info:
        AdapterProfileRegistry(("alpaca_paper",), {}, discovered={})

    assert exc_info.value.code == "broker_profile_unknown"


def test_registry_rejects_duplicate_builtin_entrypoint() -> None:
    with pytest.raises(AdapterProfileError) as exc_info:
        AdapterProfileRegistry(("sim",), {}, discovered={"sim": "example:create"})

    assert exc_info.value.code == "broker_profile_plugin_duplicate"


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
        ("missing_package",),
        {},
        discovered={"missing_package": "package_that_does_not_exist:create_adapter"},
    )

    with pytest.raises(AdapterProfileError) as exc_info:
        registry.load("missing_package")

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
