"""Dependency-free Phase 0 contract-fixture verification.

Run directly with Python so the baseline remains verifiable even in a checkout
that has not installed the test extras.
"""

from __future__ import annotations

import json
from pathlib import Path
import xml.etree.ElementTree as ET


FIXTURES = Path(__file__).with_name("fixtures")


def _load_json(name: str) -> dict[str, object]:
    payload = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def verify() -> None:
    ib = _load_json("ib_scanner_capabilities.json")
    synthetic = _load_json("synthetic_rest_adapter_capability.json")
    contracts = _load_json("screener_contract_examples.json")
    snapshots = _load_json("ib_scanner_snapshots.json")
    enrichment = _load_json("ib_news_and_float_samples.json")

    assert ib["schemaVersion"] == synthetic["schemaVersion"]
    assert ib["verification"]["liveVerified"] is True  # type: ignore[index]
    assert ib["supported"] is True
    assert ib["limits"]["maxConcurrentDiscoverySources"] == 10  # type: ignore[index]
    assert ib["limits"]["maxRowsPerSnapshot"] == 50  # type: ignore[index]
    assert ib["v1StartAllowed"] is False
    assert synthetic["v1StartAllowed"] is False
    assert synthetic["physicalTaskExample"]["taskType"] == "DISCOVERY_REST_REFRESH"  # type: ignore[index]

    definition = contracts["definition"]
    assert definition["schemaVersion"] == "screener.definition.v1"  # type: ignore[index]
    assert definition["combination"] == "ALL"  # type: ignore[index]
    assert contracts["immutableUpdateRejection"]["code"] == "screener_adapter_binding_immutable"  # type: ignore[index]
    assert contracts["crossAdapterReferenceRejection"]["code"] == "screener_cross_adapter_reference"  # type: ignore[index]

    sequences = [item["sequence"] for item in snapshots["snapshots"]]  # type: ignore[index]
    assert sequences == sorted(sequences)
    assert len(sequences) == len(set(sequences))
    assert snapshots["replaceSemantics"] is True

    fields = enrichment["fields"]
    assert fields["float_shares"]["startBlocking"] is True  # type: ignore[index]
    assert fields["float_shares"]["liveFilterProbe"]["nativeCode"] == 10360  # type: ignore[index]
    assert fields["has_news"]["currentProfileAvailable"] is True  # type: ignore[index]

    root = ET.parse(FIXTURES / "ib_scanner_parameters_sample.xml").getroot()
    assert root.attrib["fixtureSource"] == "live-ib-paper-sanitized"
    assert root.attrib["liveVerified"] == "true"
    scan_codes = {
        (node.text or "").strip()
        for node in root.iter("scanCode")
    }
    assert {"TOP_PERC_GAIN", "HOT_BY_VOLUME"}.issubset(scan_codes)
    filter_codes = {
        (node.text or "").strip()
        for node in root.iter("code")
    }
    assert {"priceAbove", "priceBelow", "floatSharesBelow"}.issubset(filter_codes)


if __name__ == "__main__":
    verify()
    print("Phase 0 contract fixtures: PASS")
