from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest
from pydantic import ValidationError

from src.screeners.capabilities import project_screener_capability
from src.screeners.service import _stored_definition
from src.screeners.compiler import (
    ScreenerCompileError,
    ScreenerDefinition,
    ScreenersCompiler,
)


CATALOG_VERSION = "ib:catalog:1"


def _profile():
    return project_screener_capability(
        {
            "adapter_id": "ibkr_paper",
            "display_name": "IBKR Paper Adapter",
            "adapter_version": "0.2.0",
            "environment": "PAPER",
            "capabilities": {
                "supports_screener": True,
                "supports_scanner": True,
                "native": {
                    "screener": {"provider": "ib"},
                    "scanner": {
                        "supported": True,
                        "streaming": True,
                        "maxConcurrentSubscriptions": 10,
                        "maxRowsPerSnapshot": 50,
                    },
                },
            },
        },
        probed_at=datetime(2026, 8, 11, tzinfo=timezone.utc),
    )


def _definition() -> dict[str, Any]:
    return {
        "schemaVersion": "screener.definition.v1",
        "id": "small-cap-hod",
        "revision": 1,
        "name": "Small Cap - High of Day Momentum",
        "adapterBinding": {
            "bindingId": "binding-ib-paper-1",
            "adapterId": "ibkr_paper",
            "provider": "ib",
            "environment": "PAPER",
            "connectionProfileId": "ibkr_paper",
            "createdWithCapabilityVersion": "ibkr_paper:0.2.0:screener-v1",
        },
        "discoverySources": [
            {
                "id": "gainers",
                "catalogKey": "TOP_PERC_GAIN",
                "catalogVersion": CATALOG_VERSION,
                "instrument": "STK",
                "locationCode": "STK.US.MAJOR",
                "maxRows": 50,
                "parameters": {"priceAbove": 2, "priceBelow": 20},
                "parameterOperators": {"priceAbove": "GTE", "priceBelow": "LTE"},
            },
        ],
        "combination": "ALL",
        "fields": [
            {"key": "price"},
            {"key": "sessionCumVolume"},
            {"key": "has_news"},
            {"key": "high_of_day"},
        ],
        "customFields": [
            {
                "key": "relative_volume",
                "name": "Relative Volume",
                "expression": "sessionCumVolume / mean_by_session_time(sessionCumVolume, 20)",
            }
        ],
        "filters": [
            {"fieldKey": "price", "operator": "BETWEEN", "value": [2, 20]},
            {"fieldKey": "relative_volume", "operator": "GTE", "value": 5},
            {"fieldKey": "has_news", "operator": "EQ", "value": True},
        ],
        "filterCombination": "ALL",
        "detector": {"type": "NEW_HIGH_OF_DAY", "cooldownSeconds": 60},
        "runtime": {
            "mode": "SESSION",
            "timezone": "America/New_York",
            "sessionStart": "04:00",
            "sessionEnd": "16:00",
        },
        "actions": {"mode": "MANUAL", "browserNotification": True},
    }


def _catalog() -> dict[tuple[str, str], dict[str, object]]:
    return {
        ("discovery_source", "TOP_PERC_GAIN"): {"key": "TOP_PERC_GAIN"},
        ("native_field", "priceAbove"): {"key": "priceAbove", "operators": ["GTE"]},
        ("native_field", "priceBelow"): {"key": "priceBelow", "operators": ["LTE"]},
    }


def test_v1_definition_compiles_primary_scan_and_native_filters_as_one_task() -> None:
    plan = ScreenersCompiler().compile(
        _definition(),
        capability=_profile(),
        catalog_items=_catalog(),
        active_catalog_version=CATALOG_VERSION,
        for_start=True,
    )

    assert plan.discoveryCombination == "ALL"
    assert plan.tasks[0]["input"]["parameterOperators"] == {
        "priceAbove": "GTE",
        "priceBelow": "LTE",
    }
    assert plan.filterCombination == "ALL"
    assert [task["task_type"] for task in plan.tasks] == [
        "DISCOVERY_SUBSCRIPTION",
        "MARKET_STREAM",
        "HISTORY_QUERY",
        "NEWS_STREAM",
    ]
    assert plan.estimatedCost["contractDetailQueriesPerCandidate"] == 0
    assert plan.tasks[0]["input"]["sourceKey"] == "TOP_PERC_GAIN"
    assert plan.tasks[0]["semantic_profile"] == {
        "primaryScanCode": True,
        "nativeFilterExecution": "SAME_SCANNER_REQUEST",
    }
    assert plan.featurePlan[0]["featureName"] == "relative_volume"
    assert plan.featurePlan[0]["requiredLookbackSessions"] == 20
    assert plan.estimatedCost == {
        "discoverySubscriptions": 1,
        "contractDetailQueriesPerCandidate": 0,
        "marketStreamsPerCandidate": 1,
        "historyQueriesPerCandidate": 1,
        "newsQueriesPerCandidate": 1,
        "derivedFeatures": 1,
    }


def test_compiler_includes_optional_secondary_sort() -> None:
    definition = _definition()
    definition["fields"].append({"key": "volume"})
    definition["secondarySort"] = {"fieldKey": "volume", "direction": "DESC"}

    plan = ScreenersCompiler().compile(
        definition,
        capability=_profile(),
        catalog_items=_catalog(),
        active_catalog_version=CATALOG_VERSION,
    )

    assert plan.secondarySort == {"fieldKey": "volume", "direction": "DESC"}


def test_compiler_rejects_secondary_sort_field_without_enrichment_selection() -> None:
    definition = _definition()
    definition["secondarySort"] = {"fieldKey": "volume", "direction": "DESC"}

    with pytest.raises(ScreenerCompileError) as exc_info:
        ScreenersCompiler().compile(
            definition,
            capability=_profile(),
            catalog_items=_catalog(),
            active_catalog_version=CATALOG_VERSION,
        )

    assert exc_info.value.code == "screener_secondary_sort_field_unavailable"


def test_compiler_accepts_definition_without_optional_hod_detector() -> None:
    definition = _definition()
    definition["detector"] = None

    plan = ScreenersCompiler().compile(
        definition,
        capability=_profile(),
        catalog_items=_catalog(),
        active_catalog_version=CATALOG_VERSION,
    )

    assert plan.detector is None


def test_definition_rejects_more_than_one_primary_scan_code() -> None:
    definition = _definition()
    definition["discoverySources"].append(
        {
            **definition["discoverySources"][0],
            "id": "second-scan-code",
            "catalogKey": "HOT_BY_VOLUME",
        }
    )
    with pytest.raises(ValidationError):
        ScreenerDefinition.model_validate(definition)


def test_legacy_stored_definition_keeps_only_the_primary_scan_code() -> None:
    payload = _definition()
    payload["discoverySources"].append(
        {
            **payload["discoverySources"][0],
            "id": "legacy-secondary",
            "catalogKey": "HOT_BY_VOLUME",
        }
    )

    migrated = _stored_definition({"definition": payload})

    assert [source.catalogKey for source in migrated.discoverySources] == [
        "TOP_PERC_GAIN"
    ]


def test_compiler_rejects_operator_that_conflicts_with_native_scanner_field() -> None:
    definition = _definition()
    definition["discoverySources"][0]["parameterOperators"]["priceAbove"] = "LTE"
    with pytest.raises(ScreenerCompileError) as error:
        ScreenersCompiler().compile(
            definition,
            capability=_profile(),
            catalog_items=_catalog(),
            active_catalog_version=CATALOG_VERSION,
        )
    assert error.value.code == "screener_native_filter_operator_not_supported"


def test_definition_schema_rejects_union_or_filter_or() -> None:
    definition = _definition()
    definition["combination"] = "ANY"
    with pytest.raises(ValidationError):
        ScreenerDefinition.model_validate(definition)

    definition = _definition()
    definition["filterCombination"] = "ANY"
    with pytest.raises(ValidationError):
        ScreenerDefinition.model_validate(definition)


def test_compiler_rejects_stale_catalog_and_cross_adapter_binding() -> None:
    compiler = ScreenersCompiler()
    with pytest.raises(ScreenerCompileError) as stale:
        compiler.compile(
            _definition(),
            capability=_profile(),
            catalog_items=_catalog(),
            active_catalog_version="ib:catalog:2",
        )
    assert stale.value.code == "screener_catalog_item_stale"

    definition = _definition()
    definition["adapterBinding"]["adapterId"] = "future_rest"
    with pytest.raises(ScreenerCompileError) as cross_adapter:
        compiler.compile(
            definition,
            capability=_profile(),
            catalog_items=_catalog(),
            active_catalog_version=CATALOG_VERSION,
        )
    assert cross_adapter.value.code == "screener_cross_adapter_reference"


def test_compiler_uses_shared_formula_cycle_validation() -> None:
    definition = _definition()
    definition["customFields"] = [
        {"key": "a", "name": "A", "expression": "b + 1"},
        {"key": "b", "name": "B", "expression": "a + 1"},
    ]
    definition["filters"] = []

    with pytest.raises(ScreenerCompileError) as error:
        ScreenersCompiler().compile(
            definition,
            capability=_profile(),
            catalog_items=_catalog(),
            active_catalog_version=CATALOG_VERSION,
        )

    assert error.value.code == "derived_feature_dependency_cycle"


def test_unverified_catalog_override_can_preview_but_cannot_start() -> None:
    catalog = _catalog()
    catalog[("native_field", "priceAbove")] = {
        "compatibility": {"override": True, "unverified": True}
    }
    compiler = ScreenersCompiler()

    compiler.compile(
        _definition(),
        capability=_profile(),
        catalog_items=catalog,
        active_catalog_version=CATALOG_VERSION,
        for_start=False,
    )
    with pytest.raises(ScreenerCompileError) as error:
        compiler.compile(
            _definition(),
            capability=_profile(),
            catalog_items=catalog,
            active_catalog_version=CATALOG_VERSION,
            for_start=True,
        )

    assert error.value.code == "screener_catalog_override_unverified"


def test_future_rest_adapter_compiles_interval_task_but_v1_start_is_blocked() -> None:
    manifest = {
        "adapter_id": "alpaca_basic",
        "display_name": "Alpaca Basic",
        "adapter_version": "0.1.0",
        "environment": "PAPER",
        "capabilities": {
            "supports_screener": True,
            "supports_scanner": False,
            "native": {
                "screener": {
                    "provider": "alpaca",
                    "discoveryExecutionModes": ["INTERVAL"],
                    "defaultIntervalSeconds": 60,
                    "maxConcurrentDiscoverySources": 1,
                    "maxRowsPerRefresh": 50,
                }
            },
        },
    }
    profile = project_screener_capability(manifest)
    definition = _definition()
    definition["adapterBinding"].update(
        {
            "adapterId": "alpaca_basic",
            "provider": "alpaca",
            "environment": "PAPER",
        }
    )
    definition["discoverySources"] = [definition["discoverySources"][0]]
    definition["discoverySources"][0]["parameters"] = {}
    definition["discoverySources"][0]["parameterOperators"] = {}

    plan = ScreenersCompiler().compile(
        definition,
        capability=profile,
        catalog_items={("discovery_source", "TOP_PERC_GAIN"): {}},
        active_catalog_version=CATALOG_VERSION,
        for_start=False,
    )

    assert plan.tasks[0]["task_type"] == "DISCOVERY_REST_REFRESH"
    assert plan.tasks[0]["schedule"] == {
        "mode": "INTERVAL",
        "intervalSeconds": 60,
    }
    with pytest.raises(ScreenerCompileError) as error:
        ScreenersCompiler().compile(
            definition,
            capability=profile,
            catalog_items={("discovery_source", "TOP_PERC_GAIN"): {}},
            active_catalog_version=CATALOG_VERSION,
            for_start=True,
        )
    assert error.value.code == "screener_capability_not_verified"
