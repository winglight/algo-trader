from __future__ import annotations

from src.screeners.compiler import ScreenersCompiler
from src.screeners.presets import SmallCapHodPresetRequest, build_small_cap_hod_preset

from .test_compiler import CATALOG_VERSION, _profile


def test_small_cap_hod_preset_is_unified_ib_definition_and_compiles() -> None:
    capability = _profile()
    definition = build_small_cap_hod_preset(
        SmallCapHodPresetRequest(),
        capability=capability,
        catalog_version=CATALOG_VERSION,
    )
    catalog = {
        ("discovery_source", "TOP_AFTER_HOURS_PERC_GAIN"): {},
        ("native_field", "priceAbove"): {},
        ("native_field", "priceBelow"): {},
        ("native_field", "floatSharesBelow"): {},
    }

    plan = ScreenersCompiler().compile(
        definition,
        capability=capability,
        catalog_items=catalog,
        active_catalog_version=CATALOG_VERSION,
    )

    assert definition.combination == "ALL"
    assert definition.filterCombination == "ALL"
    assert [source.catalogKey for source in definition.discoverySources] == [
        "TOP_AFTER_HOURS_PERC_GAIN"
    ]
    assert definition.discoverySources[0].parameters["floatSharesBelow"] == 20_000_000
    assert definition.discoverySources[0].parameterOperators == {
        "priceAbove": "GTE",
        "priceBelow": "LTE",
        "floatSharesBelow": "LTE",
    }
    assert "float_shares" in {field.key for field in definition.fields}
    assert {item.fieldKey for item in definition.filters} == {
        "relative_volume",
        "has_news",
    }
    assert definition.customFields[0].key == "relative_volume"
    assert plan.estimatedCost["discoverySubscriptions"] == 1
    assert {task["task_type"] for task in plan.tasks} >= {
        "DISCOVERY_SUBSCRIPTION",
        "MARKET_STREAM",
        "HISTORY_QUERY",
        "NEWS_STREAM",
    }
