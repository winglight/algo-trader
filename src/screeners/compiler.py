"""Compile adapter-neutral Screener definitions into normalized physical plans."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from algo_trader_broker_sdk.dto import ScreenerPhysicalTask
from algo_trader_broker_sdk.serialization import dataclass_to_payload
from ati_shared_sdk.common.workflow_runtime import (
    FormulaFeatureCompilationError,
    compile_formula_features,
)

from .capabilities import ScreenerCapabilityProfile


class ScreenerCompileError(ValueError):
    def __init__(self, code: str, message: str, *, path: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.path = path


class AdapterBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bindingId: str = Field(min_length=1, max_length=191)
    adapterId: str = Field(min_length=1, max_length=191)
    provider: str = Field(min_length=1, max_length=64)
    environment: str = Field(min_length=1, max_length=32)
    connectionProfileId: str = Field(min_length=1, max_length=191)
    createdWithCapabilityVersion: str = Field(min_length=1, max_length=191)


class DiscoverySource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=191)
    catalogKey: str = Field(min_length=1, max_length=255)
    catalogVersion: str = Field(min_length=1, max_length=191)
    instrument: str = "STK"
    locationCode: str = "STK.US.MAJOR"
    maxRows: int = Field(default=50, ge=1, le=500)
    parameters: dict[str, str | int | float | bool | None] = Field(default_factory=dict)
    parameterOperators: dict[
        str, Literal["EQ", "NE", "GT", "GTE", "LT", "LTE", "BETWEEN", "IN"]
    ] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _operators_reference_parameters(self) -> "DiscoverySource":
        if not set(self.parameterOperators).issubset(self.parameters):
            raise ValueError("Native parameter operators must reference selected parameters")
        return self


class FieldSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=255)
    required: bool = True


class CustomField(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=255)
    expression: str = Field(min_length=1, max_length=4096)


class FilterCondition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fieldKey: str = Field(min_length=1, max_length=255)
    operator: Literal["EQ", "NE", "GT", "GTE", "LT", "LTE", "BETWEEN", "IN"]
    value: Any


SECONDARY_SORT_FIELD_KEYS = frozenset(
    {
        "price",
        "change_pct",
        "volume",
        "relative_volume",
        "high_of_day",
    }
)


class SecondarySortDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fieldKey: Literal[
        "price",
        "change_pct",
        "volume",
        "relative_volume",
        "high_of_day",
    ]
    direction: Literal["ASC", "DESC"] = "DESC"


class DetectorDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["NEW_HIGH_OF_DAY"]
    minBreakPct: float = Field(default=0.0, ge=0.0)
    cooldownSeconds: int = Field(default=60, ge=0, le=86_400)


class RuntimeDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["SESSION"] = "SESSION"
    timezone: str = "America/New_York"
    sessionStart: str = "04:00"
    sessionEnd: str = "16:00"
    scanIntervalSeconds: int = Field(default=300, ge=60, le=3600)
    resultLimit: int = Field(default=3, ge=1, le=20)
    candidateTtlSeconds: int = Field(default=60, ge=1, le=3600)


class ActionDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["MANUAL", "AUTO_PAPER"] = "MANUAL"
    browserNotification: Literal[True] = True
    telegramNotification: bool = False
    strategyPackageId: int | None = Field(default=None, gt=0)
    strategyVersionId: int | None = Field(default=None, gt=0)
    deploymentTemplateId: str | None = Field(default=None, min_length=1, max_length=191)
    runtimeProfileKey: str = Field(
        default="strategy-spec-service-default", min_length=1, max_length=191
    )
    maxActiveDeployments: int = Field(default=3, ge=1, le=100)
    perSymbolCooldownSeconds: int = Field(default=1800, ge=0, le=604800)

    @model_validator(mode="after")
    def _auto_paper_target_is_exact(self) -> "ActionDefinition":
        if self.mode == "AUTO_PAPER" and not (
            self.strategyPackageId and self.strategyVersionId and self.deploymentTemplateId
        ):
            raise ValueError("AUTO_PAPER requires an exact deployment target")
        return self


class ScreenerDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schemaVersion: Literal["screener.definition.v1"] = "screener.definition.v1"
    id: str = Field(min_length=1, max_length=191)
    revision: int = Field(default=1, ge=1)
    name: str = Field(min_length=1, max_length=255)
    adapterBinding: AdapterBinding
    # V1 has one ranked native scanner request. The scan code selects the
    # ranking and its native parameters are submitted as filter options in
    # that same request.
    discoverySources: list[DiscoverySource] = Field(min_length=1, max_length=1)
    combination: Literal["ALL"] = "ALL"
    fields: list[FieldSelection]
    customFields: list[CustomField] = Field(default_factory=list)
    filters: list[FilterCondition] = Field(default_factory=list)
    filterCombination: Literal["ALL"] = "ALL"
    secondarySort: SecondarySortDefinition | None = None
    detector: DetectorDefinition | None = None
    runtime: RuntimeDefinition
    actions: ActionDefinition

    @field_validator("discoverySources")
    @classmethod
    def _source_ids_are_unique(cls, value: list[DiscoverySource]) -> list[DiscoverySource]:
        ids = [item.id for item in value]
        if len(ids) != len(set(ids)):
            raise ValueError("Discovery source IDs must be unique")
        return value

    @field_validator("fields")
    @classmethod
    def _field_keys_are_unique(cls, value: list[FieldSelection]) -> list[FieldSelection]:
        keys = [item.key for item in value]
        if len(keys) != len(set(keys)):
            raise ValueError("Field keys must be unique")
        return value


class CompiledScreenerPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schemaVersion: str = "screener.physical-plan.v1"
    definitionId: str
    definitionRevision: int
    definitionHash: str
    adapterBinding: AdapterBinding
    discoveryCombination: Literal["ALL"] = "ALL"
    filterCombination: Literal["ALL"] = "ALL"
    tasks: list[dict[str, Any]]
    featurePlan: list[dict[str, Any]]
    filters: list[dict[str, Any]]
    secondarySort: dict[str, Any] | None = None
    detector: dict[str, Any] | None = None
    runtime: dict[str, Any]
    actions: dict[str, Any]
    estimatedCost: dict[str, int]


_STREAM_FIELDS = {
    "price",
    "change_pct",
    "volume",
    "relative_volume",
    "high_of_day",
    "sessionCumVolume",
}
_HISTORY_FIELDS = {
    "change_pct",
    "relative_volume",
    "high_of_day",
    "sessionCumVolume",
}
_NEWS_FIELDS = {"has_news"}


class ScreenersCompiler:
    def compile(
        self,
        definition: ScreenerDefinition | Mapping[str, Any],
        *,
        capability: ScreenerCapabilityProfile,
        catalog_items: Mapping[tuple[str, str], Mapping[str, Any]],
        active_catalog_version: str,
        for_start: bool = False,
    ) -> CompiledScreenerPlan:
        logical = (
            definition
            if isinstance(definition, ScreenerDefinition)
            else ScreenerDefinition.model_validate(definition)
        )
        self._validate_binding(logical, capability)
        if for_start and not capability.v1StartAllowed:
            raise ScreenerCompileError(
                "screener_capability_not_verified",
                "The bound adapter cannot start this Screener in V1",
            )
        max_sources = capability.steps.get("discovery", {}).get("maxSources")
        if isinstance(max_sources, int) and len(logical.discoverySources) > max_sources:
            raise ScreenerCompileError(
                "screener_discovery_source_limit_exceeded",
                "Discovery source count exceeds the adapter limit",
                path="discoverySources",
            )

        tasks: list[ScreenerPhysicalTask] = []
        discovery_modes = capability.steps.get("discovery", {}).get("executionModes", [])
        discovery_mode = (
            "SUBSCRIPTION"
            if "SUBSCRIPTION" in discovery_modes
            else "INTERVAL"
            if "INTERVAL" in discovery_modes
            else None
        )
        if discovery_mode is None:
            raise ScreenerCompileError(
                "screener_discovery_not_supported",
                "The bound adapter exposes no normalized discovery execution mode",
                path="discoverySources",
            )
        for index, source in enumerate(logical.discoverySources, start=1):
            source_item = self._require_catalog_item(
                catalog_items,
                kind="discovery_source",
                key=source.catalogKey,
                selected_version=source.catalogVersion,
                active_version=active_catalog_version,
                path=f"discoverySources.{index - 1}",
            )
            self._reject_unverified_override(
                source_item,
                for_start=for_start,
                path=f"discoverySources.{index - 1}",
            )
            for parameter_key in source.parameters:
                parameter_item = self._require_catalog_item(
                    catalog_items,
                    kind="native_field",
                    key=parameter_key,
                    selected_version=source.catalogVersion,
                    active_version=active_catalog_version,
                    path=f"discoverySources.{index - 1}.parameters.{parameter_key}",
                )
                self._reject_unverified_override(
                    parameter_item,
                    for_start=for_start,
                    path=(f"discoverySources.{index - 1}.parameters.{parameter_key}"),
                )
                supported_operators = {
                    str(value).upper() for value in parameter_item.get("operators", [])
                }
                selected_operator = source.parameterOperators.get(parameter_key)
                if (
                    selected_operator
                    and supported_operators
                    and selected_operator not in supported_operators
                ):
                    raise ScreenerCompileError(
                        "screener_native_filter_operator_not_supported",
                        "The selected operator does not match the native scanner field",
                        path=(
                            f"discoverySources.{index - 1}." f"parameterOperators.{parameter_key}"
                        ),
                    )
            tasks.append(
                ScreenerPhysicalTask(
                    task_type=(
                        "DISCOVERY_SUBSCRIPTION"
                        if discovery_mode == "SUBSCRIPTION"
                        else "DISCOVERY_REST_REFRESH"
                    ),
                    logical_stage_key=f"discovery.source.{index}",
                    adapter_binding_id=logical.adapterBinding.bindingId,
                    input={
                        "sourceKey": source.catalogKey,
                        "instrument": source.instrument,
                        "locationCode": source.locationCode,
                        "maxRows": source.maxRows,
                        "parameters": source.parameters,
                        "parameterOperators": source.parameterOperators,
                    },
                    schedule={
                        "mode": discovery_mode,
                        **(
                            {
                                "intervalSeconds": (
                                    capability.steps["discovery"].get("defaultIntervalSeconds")
                                    or 60
                                )
                            }
                            if discovery_mode == "INTERVAL"
                            else {}
                        ),
                    },
                    budget={"rows": source.maxRows},
                    semantic_profile={
                        "primaryScanCode": True,
                        "nativeFilterExecution": "SAME_SCANNER_REQUEST",
                    },
                )
            )

        selected_fields = {item.key for item in logical.fields}
        if (
            logical.secondarySort is not None
            and logical.secondarySort.fieldKey not in selected_fields
        ):
            raise ScreenerCompileError(
                "screener_secondary_sort_field_unavailable",
                "Secondary sort field must be selected for enrichment",
                path="secondarySort.fieldKey",
            )
        if (
            logical.secondarySort is not None
            and logical.secondarySort.fieldKey == "relative_volume"
            and not any(field.key == "relative_volume" for field in logical.customFields)
        ):
            raise ScreenerCompileError(
                "screener_secondary_sort_field_unavailable",
                "Relative volume sorting requires the relative_volume custom field",
                path="secondarySort.fieldKey",
            )
        unknown_filters = {
            item.fieldKey
            for item in logical.filters
            if item.fieldKey not in selected_fields | {field.key for field in logical.customFields}
        }
        if unknown_filters:
            raise ScreenerCompileError(
                "screener_filter_field_unavailable",
                f"Filter fields are unavailable: {sorted(unknown_filters)}",
                path="filters",
            )
        if selected_fields & _STREAM_FIELDS:
            tasks.append(
                self._task(
                    logical,
                    task_type="MARKET_STREAM",
                    stage="fields.market",
                    schedule="ON_SYMBOL_ENTER",
                    input={"fields": sorted(selected_fields & _STREAM_FIELDS)},
                    output="screener.field_update.v1",
                )
            )
        if selected_fields & _HISTORY_FIELDS:
            tasks.append(
                self._task(
                    logical,
                    task_type="HISTORY_QUERY",
                    stage="fields.history",
                    schedule="ON_SYMBOL_ENTER",
                    input={
                        "fields": sorted(selected_fields & _HISTORY_FIELDS),
                        "lookbackSessions": 20,
                    },
                    output="screener.history.v1",
                )
            )
        if selected_fields & _NEWS_FIELDS:
            tasks.append(
                self._task(
                    logical,
                    task_type="NEWS_STREAM",
                    stage="fields.news",
                    schedule="ON_SYMBOL_ENTER",
                    input={"fields": sorted(selected_fields & _NEWS_FIELDS)},
                    output="screener.news_metadata.v1",
                )
            )

        feature_config = {
            "featureOutputs": sorted(selected_fields),
            "derivedFeatures": {field.key: field.expression for field in logical.customFields},
        }
        try:
            compiled_features = compile_formula_features(feature_config)
        except FormulaFeatureCompilationError as exc:
            raise ScreenerCompileError(
                exc.code,
                str(exc),
                path=f"customFields.{exc.feature_name}" if exc.feature_name else "customFields",
            ) from exc
        feature_plan = [item.analysis.as_dict() for item in compiled_features]
        definition_payload = logical.model_dump(mode="json")
        definition_hash = hashlib.sha256(
            json.dumps(
                definition_payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
        return CompiledScreenerPlan(
            definitionId=logical.id,
            definitionRevision=logical.revision,
            definitionHash=definition_hash,
            adapterBinding=logical.adapterBinding,
            tasks=[dataclass_to_payload(task) for task in tasks],
            featurePlan=feature_plan,
            filters=[item.model_dump(mode="json") for item in logical.filters],
            secondarySort=(
                logical.secondarySort.model_dump(mode="json")
                if logical.secondarySort is not None
                else None
            ),
            detector=(
                logical.detector.model_dump(mode="json")
                if logical.detector is not None
                else None
            ),
            runtime=logical.runtime.model_dump(mode="json"),
            actions=logical.actions.model_dump(mode="json"),
            estimatedCost={
                "discoverySubscriptions": len(logical.discoverySources),
                # Classification is presentation-only and is loaded when the
                # Candidates page is opened, never in qualification runtime.
                "contractDetailQueriesPerCandidate": 0,
                "marketStreamsPerCandidate": int(bool(selected_fields & _STREAM_FIELDS)),
                "historyQueriesPerCandidate": int(bool(selected_fields & _HISTORY_FIELDS)),
                "newsQueriesPerCandidate": int(bool(selected_fields & _NEWS_FIELDS)),
                "derivedFeatures": len(compiled_features),
            },
        )

    @staticmethod
    def _validate_binding(
        definition: ScreenerDefinition, capability: ScreenerCapabilityProfile
    ) -> None:
        binding = definition.adapterBinding
        if (
            binding.adapterId != capability.adapter.id
            or binding.provider != capability.adapter.provider
            or binding.environment != capability.adapter.environment
        ):
            raise ScreenerCompileError(
                "screener_cross_adapter_reference",
                "Definition adapter binding does not match the capability profile",
                path="adapterBinding",
            )

    @staticmethod
    def _require_catalog_item(
        catalog_items: Mapping[tuple[str, str], Mapping[str, Any]],
        *,
        kind: str,
        key: str,
        selected_version: str,
        active_version: str,
        path: str,
    ) -> Mapping[str, Any]:
        if selected_version != active_version:
            raise ScreenerCompileError(
                "screener_catalog_item_stale",
                "Definition references a non-active Catalog version",
                path=path,
            )
        item = catalog_items.get((kind, key))
        if item is None:
            raise ScreenerCompileError(
                "screener_catalog_item_unavailable",
                f"Catalog item is unavailable: {kind}:{key}",
                path=path,
            )
        return item

    @staticmethod
    def _task(
        definition: ScreenerDefinition,
        *,
        task_type: str,
        stage: str,
        schedule: str,
        input: Mapping[str, Any],
        output: str,
    ) -> ScreenerPhysicalTask:
        return ScreenerPhysicalTask(
            task_type=task_type,
            logical_stage_key=stage,
            adapter_binding_id=definition.adapterBinding.bindingId,
            input=input,
            schedule={"mode": schedule},
            budget={},
            semantic_profile={"provider": definition.adapterBinding.provider},
            output_contract=output,
        )

    @staticmethod
    def _reject_unverified_override(item: Mapping[str, Any], *, for_start: bool, path: str) -> None:
        compatibility = item.get("compatibility")
        if (
            for_start
            and isinstance(compatibility, Mapping)
            and compatibility.get("override") is True
            and compatibility.get("unverified") is not False
        ):
            raise ScreenerCompileError(
                "screener_catalog_override_unverified",
                "An unverified Catalog override cannot be used to start a Screener",
                path=path,
            )


__all__ = [
    "CompiledScreenerPlan",
    "ScreenerCompileError",
    "ScreenerDefinition",
    "SecondarySortDefinition",
    "SECONDARY_SORT_FIELD_KEYS",
    "ScreenersCompiler",
]
