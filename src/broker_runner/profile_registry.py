"""Allowlisted adapter profile discovery and startup resolution."""

from __future__ import annotations

from importlib import metadata
from dataclasses import replace
from typing import Any, Iterable, Mapping

from src.broker_runner.plugin_loader import load_adapter
from src.broker_runner.profile_models import (
    AdapterProfileDefinition,
    AdapterProfileError,
    AdapterProfileState,
    validate_profile_id,
)
from src.broker_runner.profile_settings import profile_settings
from ati_shared_sdk.common.broker.errors import BrokerContractError


ENTRY_POINT_GROUP = "algo_trader.broker_adapters"
IBKR_PAPER_PROVIDER_ENV = "BROKER_RUNNER_IBKR_PAPER_PROVIDER"
ASSET_CAPABILITY_GATE_ENV = "BROKER_ASSET_CAPABILITY_GATE_ENABLED"
BUILTIN_PROFILES = {
    "sim": AdapterProfileDefinition(
        profile_id="sim",
        display_name="Sim Adapter",
        plugin_name="sim",
        source_kind="builtin",
        entrypoint="src.broker_adapters.sim:create_adapter",
        settings_namespace="BROKER_RUNNER_SIM_",
        environment="SIMULATED",
    ),
    "ibkr_paper": AdapterProfileDefinition(
        profile_id="ibkr_paper",
        display_name="IBKR Paper Adapter",
        plugin_name="ibkr_paper",
        source_kind="builtin",
        entrypoint="src.broker_adapters.ibkr_paper:create_adapter",
        settings_namespace="BROKER_RUNNER_IB_",
        environment="PAPER",
    ),
    "projectx_topstep": AdapterProfileDefinition(
        profile_id="projectx_topstep",
        display_name="TopstepX / ProjectX Adapter",
        plugin_name="projectx_topstep",
        source_kind="builtin",
        entrypoint="src.broker_adapters.projectx_topstep:create_adapter",
        settings_namespace="BROKER_RUNNER_PROJECTX_",
        environment="PROP_FIRM",
    ),
}
EXTERNAL_PROFILES = {
    "alpaca_paper": AdapterProfileDefinition(
        profile_id="alpaca_paper",
        display_name="Alpaca Paper Adapter",
        plugin_name="alpaca_paper",
        source_kind="package",
        entrypoint="algo_trader_broker_adapter_alpaca_paper:create_adapter",
        settings_namespace="BROKER_RUNNER_ALPACA_",
        environment="PAPER",
    ),
    "ccxt_crypto": AdapterProfileDefinition(
        profile_id="ccxt_crypto",
        display_name="OKX Demo Spot + USDT Perpetual (CCXT)",
        plugin_name="ccxt_crypto",
        source_kind="package",
        entrypoint="algo_trader_broker_adapter_ccxt_crypto:create_adapter",
        settings_namespace="BROKER_RUNNER_CCXT_CRYPTO_",
        environment="PAPER",
    ),
}


class AdapterProfileRegistry:
    def __init__(
        self,
        enabled_profile_ids: Iterable[str],
        env: Mapping[str, str],
        *,
        discovered: Mapping[str, str] | None = None,
    ) -> None:
        self._env = env
        enabled_profile_ids = tuple(enabled_profile_ids)
        discovered = dict(discovered if discovered is not None else discover_entrypoints())
        definitions = dict(BUILTIN_PROFILES)
        if "ibkr_paper" in enabled_profile_ids:
            environment = str(env.get("BROKER_RUNNER_IB_ENVIRONMENT", "paper")).strip().lower()
            definitions["ibkr_paper"] = replace(definitions["ibkr_paper"], environment=environment.upper())
        package_ibkr_entrypoint = discovered.pop("ibkr_paper", None)
        package_alpaca_entrypoint = discovered.pop("alpaca_paper", None)
        package_ccxt_crypto_entrypoint = discovered.pop("ccxt_crypto", None)

        if "ibkr_paper" in enabled_profile_ids:
            provider = str(env.get(IBKR_PAPER_PROVIDER_ENV, "core")).strip().lower()
            if provider not in {"core", "package"}:
                raise AdapterProfileError(
                    "broker_profile_provider_invalid",
                    f"{IBKR_PAPER_PROVIDER_ENV} must be core or package",
                )
            if provider == "package":
                if not package_ibkr_entrypoint:
                    raise AdapterProfileError(
                        "broker_profile_plugin_unavailable",
                        "IBKR Paper package provider was selected but is not installed",
                    )
                builtin = definitions["ibkr_paper"]
                definitions["ibkr_paper"] = AdapterProfileDefinition(
                    profile_id=builtin.profile_id,
                    display_name=builtin.display_name,
                    plugin_name=builtin.plugin_name,
                    source_kind="package",
                    entrypoint=package_ibkr_entrypoint,
                    settings_namespace=builtin.settings_namespace,
                    environment=builtin.environment,
                )

        alpaca_definition = EXTERNAL_PROFILES["alpaca_paper"]
        if package_alpaca_entrypoint:
            if package_alpaca_entrypoint != alpaca_definition.entrypoint:
                raise AdapterProfileError(
                    "broker_profile_plugin_invalid",
                    "Alpaca Paper package entry point does not match the allowlist",
                )
            definitions["alpaca_paper"] = alpaca_definition
        elif "alpaca_paper" in enabled_profile_ids:
            definitions["alpaca_paper"] = alpaca_definition

        ccxt_definition = EXTERNAL_PROFILES["ccxt_crypto"]
        if package_ccxt_crypto_entrypoint:
            if package_ccxt_crypto_entrypoint != ccxt_definition.entrypoint:
                raise AdapterProfileError(
                    "broker_profile_plugin_invalid",
                    "CCXT Crypto package entry point does not match the allowlist",
                )
            definitions["ccxt_crypto"] = ccxt_definition
        elif "ccxt_crypto" in enabled_profile_ids:
            definitions["ccxt_crypto"] = ccxt_definition

        for profile_id in discovered:
            if profile_id in definitions:
                raise AdapterProfileError(
                    "broker_profile_plugin_duplicate",
                    f"Broker adapter profile {profile_id} is registered more than once",
                )
            # Unknown installed entry points are intentionally ignored.  A new
            # adapter must first be added to the reviewed allowlist.

        self._states: dict[str, AdapterProfileState] = {}
        for raw_id in enabled_profile_ids:
            profile_id = validate_profile_id(raw_id)
            definition = definitions.get(profile_id)
            if definition is None:
                raise AdapterProfileError(
                    "broker_profile_unknown",
                    f"Unknown enabled broker adapter profile: {profile_id}",
                )
            state = AdapterProfileState(definition=definition)
            package_available = {
                "alpaca_paper": package_alpaca_entrypoint,
                "ccxt_crypto": package_ccxt_crypto_entrypoint,
            }.get(profile_id, True)
            if profile_id in EXTERNAL_PROFILES and not package_available:
                state.installed = False
                state.configuration_status = "unavailable"
                state.diagnostic_codes.append("broker_profile_plugin_unavailable")
                self._states[profile_id] = state
                continue
            try:
                profile_settings(profile_id, env)
            except AdapterProfileError as exc:
                state.configuration_status = "invalid"
                state.diagnostic_codes.append(exc.code)
            self._states[profile_id] = state

    @property
    def profile_ids(self) -> tuple[str, ...]:
        return tuple(self._states)

    def state(self, profile_id: str) -> AdapterProfileState:
        state = self._states.get(profile_id)
        if state is None:
            raise AdapterProfileError(
                "broker_active_selection_invalid",
                f"Active broker adapter profile is not enabled: {profile_id}",
            )
        return state

    def load(self, profile_id: str) -> Any:
        state = self.state(profile_id)
        if not state.installed or state.configuration_status == "unavailable":
            raise AdapterProfileError(
                "broker_profile_plugin_unavailable",
                f"Broker adapter profile {profile_id} is unavailable",
            )
        if state.configuration_status != "valid":
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                f"Broker adapter profile {profile_id} configuration is invalid",
            )
        if profile_id in {
            "alpaca_paper",
            "ccxt_crypto",
        } and str(
            self._env.get(ASSET_CAPABILITY_GATE_ENV, "false")
        ).strip().lower() not in {"1", "true", "yes", "on"}:
            raise AdapterProfileError(
                "broker_asset_capability_gate_required",
                f"{ASSET_CAPABILITY_GATE_ENV} must be enabled for external asset adapters",
            )
        try:
            adapter = load_adapter(
                state.definition.entrypoint,
                profile_settings(profile_id, self._env),
            )
        except BrokerContractError as exc:
            raise AdapterProfileError(
                "broker_profile_sdk_incompatible",
                f"Broker adapter profile {profile_id} is incompatible with the Broker SDK",
            ) from exc
        except (ImportError, AttributeError) as exc:
            raise AdapterProfileError(
                "broker_profile_plugin_unavailable",
                f"Broker adapter profile {profile_id} plugin is unavailable",
            ) from exc
        except (TypeError, ValueError) as exc:
            raise AdapterProfileError(
                "broker_profile_plugin_invalid",
                f"Broker adapter profile {profile_id} plugin contract is invalid",
            ) from exc
        manifest = adapter.manifest()
        if str(manifest.adapter_id) != profile_id:
            raise AdapterProfileError(
                "broker_profile_identity_mismatch",
                f"Broker adapter manifest identity does not match profile {profile_id}",
            )
        return adapter

    def views(self, active_profile_id: str, manifest: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            state.to_view(
                active=profile_id == active_profile_id,
                manifest=manifest if profile_id == active_profile_id else None,
            )
            for profile_id, state in self._states.items()
        ]


def discover_entrypoints() -> dict[str, str]:
    entries = metadata.entry_points()
    if hasattr(entries, "select"):
        selected = entries.select(group=ENTRY_POINT_GROUP)
    else:  # pragma: no cover - compatibility with older importlib.metadata
        selected = entries.get(ENTRY_POINT_GROUP, [])
    result: dict[str, str] = {}
    for entry in selected:
        name = str(entry.name).strip()
        if name in result:
            raise AdapterProfileError(
                "broker_profile_plugin_duplicate",
                f"Broker adapter profile {name} has duplicate entry points",
            )
        result[name] = str(entry.value).strip()
    return result
