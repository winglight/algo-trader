"""Adapter-neutral Screener capability projection."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping

from pydantic import BaseModel, ConfigDict, Field


class AdapterCard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    provider: str
    displayName: str
    environment: str
    plan: str | None = None


class SemanticNotice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    steps: list[str]
    severity: str
    titleKey: str
    messageKey: str
    values: dict[str, Any] = Field(default_factory=dict)


class ScreenerCapabilityProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schemaVersion: str = "screener.capability-profile.v1"
    profileId: str
    adapter: AdapterCard
    supported: bool
    v1StartAllowed: bool
    v1StartBlockers: list[str] = Field(default_factory=list)
    definitionSchemaVersion: str = "screener.definition.v1"
    steps: dict[str, dict[str, Any]]
    coverage: dict[str, Any]
    limits: dict[str, Any]
    semanticNotices: list[SemanticNotice] = Field(default_factory=list)
    catalogVersions: dict[str, str] = Field(default_factory=dict)
    probedAt: str


def project_screener_capability(
    manifest: Mapping[str, Any],
    *,
    catalog_versions: Mapping[str, str] | None = None,
    probed_at: datetime | None = None,
) -> ScreenerCapabilityProfile:
    adapter_id = _text(manifest.get("adapter_id"))
    display_name = _text(manifest.get("display_name")) or adapter_id
    adapter_version = _text(manifest.get("adapter_version")) or "unknown"
    environment = _text(manifest.get("environment")) or "UNKNOWN"
    capabilities = _mapping(manifest.get("capabilities"))
    native = _mapping(capabilities.get("native"))
    native_screener = _mapping(native.get("screener"))
    native_scanner = _mapping(native.get("scanner"))
    provider = _text(native_screener.get("provider")) or "unknown"
    logical_supported = bool(capabilities.get("supports_screener"))
    scanner_supported = bool(
        capabilities.get("supports_scanner")
        and native_scanner.get("supported")
        and native_scanner.get("streaming")
    )
    raw_modes = native_screener.get("discoveryExecutionModes")
    declared_modes = [
        str(item).strip().upper()
        for item in (raw_modes if isinstance(raw_modes, (list, tuple)) else [])
        if str(item).strip()
    ]
    interval_supported = "INTERVAL" in declared_modes
    discovery_available = scanner_supported or interval_supported
    is_v1_provider = provider == "ib"
    supported = logical_supported and scanner_supported and is_v1_provider
    blockers: list[str] = []
    if not logical_supported:
        blockers.append("screener_adapter_not_supported")
    if logical_supported and not discovery_available:
        blockers.append("screener_discovery_not_supported")
    if not is_v1_provider:
        blockers.append("screener_provider_not_available_in_v1")

    max_sources = _optional_int(
        native_scanner.get("maxConcurrentSubscriptions")
        if scanner_supported
        else native_screener.get("maxConcurrentDiscoverySources")
    )
    max_rows = _optional_int(
        native_scanner.get("maxRowsPerSnapshot")
        if scanner_supported
        else native_screener.get("maxRowsPerRefresh")
    )
    verified_at = _text(native_scanner.get("verifiedAt")) or None
    limits = {
        "discoverySources": {
            "value": max_sources,
            "scope": "CONNECTION",
            "source": "BROKER_MANIFEST",
            "verifiedAt": verified_at,
        },
        "rowsPerSource": {
            "value": max_rows,
            "scope": "REQUEST",
            "source": "BROKER_MANIFEST",
            "verifiedAt": verified_at,
        },
    }
    notices: list[SemanticNotice] = []
    if provider == "ib":
        notices.append(
            SemanticNotice(
                code="ib.market_data_entitlement_required",
                steps=["basics", "fields", "detector", "review"],
                severity="INFO",
                titleKey="screeners.notices.ibEntitlement.title",
                messageKey="screeners.notices.ibEntitlement.message",
            )
        )
    if blockers:
        notices.append(
            SemanticNotice(
                code="screener.v1_start_blocked",
                steps=["basics", "review"],
                severity="BLOCKING",
                titleKey="screeners.notices.startBlocked.title",
                messageKey="screeners.notices.startBlocked.message",
                values={"codes": blockers},
            )
        )

    discovery_modes: list[str] = []
    if scanner_supported:
        discovery_modes.append("SUBSCRIPTION")
    if interval_supported:
        discovery_modes.append("INTERVAL")
    return ScreenerCapabilityProfile(
        profileId=f"{adapter_id}:{adapter_version}:screener-v1",
        adapter=AdapterCard(
            id=adapter_id,
            provider=provider,
            displayName=display_name,
            environment=environment,
        ),
        supported=supported,
        v1StartAllowed=supported,
        v1StartBlockers=blockers,
        steps={
            "basics": {"supported": supported},
            "discovery": {
                "supported": discovery_available and is_v1_provider,
                "available": discovery_available,
                "catalogKind": "discovery_source",
                "multiple": False,
                "combination": ["ALL"],
                "executionModes": discovery_modes,
                "maxSources": 1 if discovery_available else 0,
                "defaultIntervalSeconds": _optional_int(
                    native_screener.get("defaultIntervalSeconds")
                ),
            },
            "fields": {"supported": supported, "catalog": supported},
            "customFields": {
                "supported": supported,
                "expressionVersion": "formula_feature_expression.v1",
            },
            "filters": {"supported": supported, "combination": ["ALL"]},
            "detector": {
                "supported": supported,
                "types": ["NEW_HIGH_OF_DAY"] if supported else [],
            },
            "runtime": {
                "supported": supported,
                "scheduleModes": ["SESSION", "SUBSCRIPTION"] if supported else [],
            },
            "actions": {"supported": supported},
        },
        coverage={
            "market": "US_EQUITIES" if provider == "ib" else "UNKNOWN",
            "realtimeFeed": (
                "ENTITLEMENT_DEPENDENT" if provider == "ib" else "UNKNOWN"
            ),
            "consolidation": (
                "ENTITLEMENT_DEPENDENT" if provider == "ib" else "UNKNOWN"
            ),
        },
        limits=limits,
        semanticNotices=notices,
        catalogVersions=dict(catalog_versions or {}),
        probedAt=(probed_at or datetime.now(timezone.utc)).isoformat(),
    )


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _text(value: object) -> str:
    return str(value or "").strip()


def _optional_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


__all__ = [
    "AdapterCard",
    "ScreenerCapabilityProfile",
    "SemanticNotice",
    "project_screener_capability",
]
