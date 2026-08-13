from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.broker_adapters.ibkr_paper.adapter import IBKRPaperAdapter
from src.screeners.capabilities import project_screener_capability
from src.screeners.catalog import CatalogError, parse_ib_scanner_catalog


ROOT = Path(__file__).resolve().parents[2]


class FakeClient:
    pass


def _ib_manifest() -> dict[str, object]:
    adapter = IBKRPaperAdapter({}, client=FakeClient())
    manifest = adapter.manifest()
    from algo_trader_broker_sdk.serialization import dataclass_to_payload

    return dataclass_to_payload(manifest)


def test_ib_manifest_projects_to_one_adapter_neutral_profile() -> None:
    profile = project_screener_capability(
        _ib_manifest(),
        catalog_versions={"discovery_source": "ib:catalog:1"},
        probed_at=datetime(2026, 8, 11, tzinfo=timezone.utc),
    )

    assert profile.schemaVersion == "screener.capability-profile.v1"
    assert profile.adapter.provider == "ib"
    assert profile.supported is True
    assert profile.v1StartAllowed is True
    assert profile.steps["discovery"] == {
        "supported": True,
        "available": True,
        "catalogKind": "discovery_source",
        "multiple": False,
        "combination": ["ALL"],
        "executionModes": ["SUBSCRIPTION"],
        "maxSources": 1,
        "defaultIntervalSeconds": None,
    }
    assert profile.limits["rowsPerSource"]["value"] == 50
    assert profile.catalogVersions == {"discovery_source": "ib:catalog:1"}
    assert all("<" not in notice.messageKey for notice in profile.semanticNotices)


def test_non_ib_manifest_is_visible_but_v1_start_is_blocked() -> None:
    manifest = _ib_manifest()
    manifest["adapter_id"] = "future_rest"
    manifest["display_name"] = "Future REST"
    capabilities = dict(manifest["capabilities"])  # type: ignore[arg-type]
    native = dict(capabilities["native"])  # type: ignore[arg-type]
    screener = dict(native["screener"])  # type: ignore[arg-type]
    screener["provider"] = "future"
    native["screener"] = screener
    capabilities["native"] = native
    manifest["capabilities"] = capabilities

    profile = project_screener_capability(manifest)

    assert profile.adapter.id == "future_rest"
    assert profile.supported is False
    assert profile.v1StartAllowed is False
    assert "screener_provider_not_available_in_v1" in profile.v1StartBlockers
    assert profile.semanticNotices[-1].severity == "BLOCKING"


def test_parser_normalizes_scan_codes_and_fields_from_one_source_version() -> None:
    xml = (ROOT / "tests/screeners/fixtures/ib_scanner_parameters_sample.xml").read_bytes()
    first = parse_ib_scanner_catalog(xml)
    second = parse_ib_scanner_catalog(xml)

    assert first.source_sha256 == second.source_sha256
    assert first.source_counts["discovery_source"] == 2
    assert first.source_counts["native_field"] == 4
    discovery = {item.key: item for item in first.items_for("discovery_source")}
    assert discovery["TOP_PERC_GAIN"].name == "Top % Gainers"
    assert discovery["TOP_PERC_GAIN"].description == "% Gainers (High-Low)"
    assert discovery["HOT_BY_VOLUME"].description == "Hot Contracts by Volume"
    assert discovery["TOP_PERC_GAIN"].compatibility["nativeKind"] == "ib_scan_code"
    fields = {item.key: item for item in first.items_for("native_field")}
    assert fields["priceAbove"].value_type == "number"
    assert fields["priceAbove"].operators == ("GTE",)
    assert fields["priceBelow"].operators == ("LTE",)


@pytest.mark.parametrize(
    "xml",
    [
        b"",
        b"<!DOCTYPE x [<!ENTITY y 'boom'>]><ScanParameterResponse />",
        b"<not-a-scanner-catalog />",
        b"<ScanParameterResponse><ScanType><scanCode>A</scanCode></ScanType></ScanParameterResponse>",
    ],
)
def test_parser_rejects_empty_unsafe_or_incomplete_catalog(xml: bytes) -> None:
    with pytest.raises(CatalogError):
        parse_ib_scanner_catalog(xml)


def test_parser_rejects_duplicate_keys_and_oversize_input() -> None:
    duplicate = b"""
    <ScanParameterResponse>
      <ScanType><scanCode>A</scanCode><displayName>A</displayName></ScanType>
      <ScanType><scanCode>A</scanCode><displayName>A2</displayName></ScanType>
      <FilterList><AbstractField><code>price</code></AbstractField></FilterList>
    </ScanParameterResponse>
    """
    with pytest.raises(CatalogError, match="duplicate"):
        parse_ib_scanner_catalog(duplicate)
    with pytest.raises(CatalogError, match="size limit"):
        parse_ib_scanner_catalog(b"x" * 1025, max_bytes=1024)


def test_parser_deduplicates_identical_instrument_and_location_entries() -> None:
    xml = b"""
    <ScanParameterResponse>
      <ScanType><scanCode>A</scanCode><displayName>A</displayName></ScanType>
      <FilterList><AbstractField><code>price</code></AbstractField></FilterList>
      <Instrument><type>Global</type><displayName>Global</displayName></Instrument>
      <Instrument><type>Global</type><displayName>Global</displayName></Instrument>
      <Location><locationCode>US</locationCode><displayName>US</displayName></Location>
      <Location><locationCode>US</locationCode><displayName>US</displayName></Location>
    </ScanParameterResponse>
    """
    document = parse_ib_scanner_catalog(xml)
    assert len(document.items_for("instrument")) == 1
    assert len(document.items_for("location")) == 1
