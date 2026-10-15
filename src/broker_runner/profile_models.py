"""Adapter profile definitions exposed by the Broker Runner registry."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal


PROFILE_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
ConfigurationStatus = Literal["valid", "invalid", "unavailable"]
ProfileSourceKind = Literal["builtin", "package"]


class AdapterProfileError(ValueError):
    """Raised when registry configuration cannot select an adapter safely."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def validate_profile_id(value: str) -> str:
    profile_id = str(value or "").strip()
    if not PROFILE_ID_PATTERN.fullmatch(profile_id):
        raise AdapterProfileError(
            "broker_profile_id_invalid",
            f"Invalid broker adapter profile ID: {profile_id or '<empty>'}",
        )
    return profile_id


@dataclass(frozen=True, slots=True)
class AdapterProfileDefinition:
    profile_id: str
    display_name: str
    plugin_name: str
    source_kind: ProfileSourceKind
    entrypoint: str
    settings_namespace: str
    environment: str | None = None
    validation_timeout_seconds: float = 8.0

    def __post_init__(self) -> None:
        validate_profile_id(self.profile_id)
        if not 1.0 <= self.validation_timeout_seconds <= 90.0:
            raise AdapterProfileError("broker_profile_definition_invalid", "Profile validation timeout must be between 1 and 90 seconds")
        if not self.display_name.strip() or not self.plugin_name.strip():
            raise AdapterProfileError(
                "broker_profile_definition_invalid",
                f"Broker profile {self.profile_id} has incomplete identity metadata",
            )
        if not self.entrypoint.strip():
            raise AdapterProfileError(
                "broker_profile_definition_invalid",
                f"Broker profile {self.profile_id} has no plugin entrypoint",
            )


@dataclass(slots=True)
class AdapterProfileState:
    definition: AdapterProfileDefinition
    enabled: bool = True
    installed: bool = True
    configuration_status: ConfigurationStatus = "valid"
    diagnostic_codes: list[str] = field(default_factory=list)

    @property
    def configured(self) -> bool:
        return self.configuration_status == "valid"

    def to_view(
        self,
        *,
        active: bool,
        manifest: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        manifest = manifest or {}
        raw_capabilities = manifest.get("capabilities") if active else None
        native_capabilities = (
            raw_capabilities.get("native")
            if isinstance(raw_capabilities, dict)
            and isinstance(raw_capabilities.get("native"), dict)
            else {}
        )
        execution_mode = str(native_capabilities.get("executionMode") or "").strip() or None
        capabilities = (
            {
                str(key): value
                for key, value in raw_capabilities.items()
                if str(key).lower() != "native"
            }
            if isinstance(raw_capabilities, dict)
            else None
        )
        return {
            "profile_id": self.definition.profile_id,
            "display_name": str(manifest.get("display_name") or self.definition.display_name),
            "environment": manifest.get("environment") or self.definition.environment,
            "enabled": self.enabled,
            "installed": self.installed,
            "configured": self.configured,
            "configuration_status": self.configuration_status,
            "active": active,
            "adapter_version": manifest.get("adapter_version") if active else None,
            "protocol_version": manifest.get("protocol_version") if active else None,
            "capabilities": capabilities,
            "execution_mode": execution_mode,
            "dry_run": execution_mode == "dry_run" if execution_mode is not None else None,
            "diagnostic_codes": list(self.diagnostic_codes),
            "validation_timeout_seconds": self.definition.validation_timeout_seconds,
        }
