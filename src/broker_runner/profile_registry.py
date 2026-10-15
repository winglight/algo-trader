"""Allowlisted adapter profile discovery and startup resolution."""

from __future__ import annotations

from importlib import metadata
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
from src.broker_adapters.registry_catalog import (
    BUILTIN_PROFILES, EXTERNAL_PROFILES, IBKR_PAPER_PROVIDER_ENV,
    ASSET_CAPABILITY_GATE_ENV, registry_definitions, validate_registry_activation,
)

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
        definitions, availability = registry_definitions(enabled_profile_ids, env, discovered)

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
            package_available = availability.get(profile_id, True)
            if definition.source_kind == "package" and not package_available:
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
        validate_registry_activation(profile_id, self._env)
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
