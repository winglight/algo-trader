#!/usr/bin/env python3
"""Validate captured Phase 5 read-only artifacts without broker mutations."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from ati_shared_sdk.common.schemas import (
    BrokerReconciliationV1,
    FundingLedgerEntryV1,
    InstrumentRefV1,
    MarketDataObjectEnvelopeV1,
    PerpetualPositionRiskV1,
)

ADAPTER_ID = "ccxt_crypto"
EXECUTION_TARGET_ID = "okx-perpetual-demo-paper-1"
MARKET_DATA_TARGET_ID = "okx-perpetual-demo-market-1"
INSTRUMENT_IDS = {
    "crypto-perpetual:BTC-USDT:USDT:OKX",
    "crypto-perpetual:ETH-USDT:USDT:OKX",
}


def _read(directory: Path, name: str) -> Any:
    return json.loads((directory / name).read_text(encoding="utf-8"))


def validate(directory: Path) -> dict[str, Any]:
    failures: list[str] = []
    manifest = _read(directory, "manifest.json")
    capabilities = manifest.get("capabilities") or {}
    native = capabilities.get("native") or {}
    if manifest.get("adapter_id") != ADAPTER_ID:
        failures.append("adapter_identity_mismatch")
    if manifest.get("environment") != "PAPER" or native.get("paperOnly") is not True:
        failures.append("paper_only_boundary_failed")
    if set(capabilities.get("asset_classes") or []) != {
        "CRYPTO_SPOT",
        "CRYPTO_PERPETUAL",
    }:
        failures.append("asset_capability_mismatch")
    execution_targets = native.get("executionTargets") or {}
    market_targets = native.get("marketDataTargets") or {}
    policy = native.get("perpetualPolicy") or {}
    if (
        execution_targets.get("CRYPTO_PERPETUAL") != EXECUTION_TARGET_ID
        or market_targets.get("CRYPTO_PERPETUAL") != MARKET_DATA_TARGET_ID
        or policy.get("positionMode") != "ONE_WAY"
        or policy.get("marginMode") != "ISOLATED"
        or str(policy.get("fixedLeverage")) != "2"
    ):
        failures.append("mode_or_leverage_mismatch")

    metadata_rows = _read(directory, "market_metadata.json")
    metadata_ids: set[str] = set()
    metadata_hashes: dict[str, str] = {}
    for raw in metadata_rows:
        aliases = {
            field.alias or name
            for name, field in InstrumentRefV1.model_fields.items()
        }
        instrument = InstrumentRefV1.model_validate(
            {key: value for key, value in raw.items() if key in aliases}
        )
        metadata_ids.add(instrument.instrument_id)
        metadata_hashes[instrument.instrument_id] = str(raw.get("metadataHash") or "")
        if (
            str(instrument.asset_class) != "CRYPTO_PERPETUAL"
            or instrument.perpetual_contract_kind != "LINEAR"
            or instrument.settlement_currency != "USDT"
        ):
            failures.append(f"invalid_instrument:{instrument.instrument_id}")
        if not metadata_hashes[instrument.instrument_id]:
            failures.append(f"metadata_hash_missing:{instrument.instrument_id}")
    if metadata_ids != INSTRUMENT_IDS:
        failures.append("instrument_allowlist_mismatch")

    objects = [
        MarketDataObjectEnvelopeV1.model_validate(item)
        for item in _read(directory, "market_data_objects.json")
    ]
    seen: dict[tuple[str, str], int] = {}
    for item in objects:
        if item.market_data_target_id != MARKET_DATA_TARGET_ID:
            failures.append("market_data_target_mismatch")
        if item.source != "OKX":
            failures.append("market_data_source_mismatch")
        if item.metadata_hash != metadata_hashes.get(item.instrument_id):
            failures.append(f"market_data_metadata_mismatch:{item.instrument_id}")
        key = (item.instrument_id, item.object_type)
        if item.sequence is None or item.sequence <= seen.get(key, 0):
            failures.append(f"market_data_sequence_invalid:{key[0]}:{key[1]}")
        else:
            seen[key] = item.sequence
    for instrument_id in INSTRUMENT_IDS:
        if {key[1] for key in seen if key[0] == instrument_id} != {
            "mark",
            "index",
            "funding",
        }:
            failures.append(f"market_data_incomplete:{instrument_id}")

    reconciliation = BrokerReconciliationV1.model_validate(
        _read(directory, "reconciliation.json")
    )
    if reconciliation.execution_target_id != EXECUTION_TARGET_ID:
        failures.append("reconciliation_target_mismatch")
    risks = [
        PerpetualPositionRiskV1.model_validate(item)
        for item in _read(directory, "position_risk.json")
    ]
    funding = [
        FundingLedgerEntryV1.model_validate(item)
        for item in _read(directory, "funding_ledger.json")
    ]
    if any(item.execution_target_id != EXECUTION_TARGET_ID for item in risks):
        failures.append("position_risk_target_mismatch")
    if any(item.execution_target_id != EXECUTION_TARGET_ID for item in funding):
        failures.append("funding_target_mismatch")
    ledger_keys = {(item.execution_target_id, item.broker_ledger_id) for item in funding}
    if len(ledger_keys) != len(funding):
        failures.append("funding_ledger_duplicate")

    return {
        "schemaVersion": "phase5-offline-acceptance.v1",
        "status": "PASS" if not failures else "FAIL",
        "failures": sorted(set(failures)),
        "counts": {
            "instruments": len(metadata_ids),
            "marketDataObjects": len(objects),
            "positionRisk": len(risks),
            "fundingLedger": len(funding),
        },
        "mutationAttempted": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("artifact_dir", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = validate(args.artifact_dir)
    rendered = json.dumps(result, indent=2, sort_keys=True)
    if args.output:
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
