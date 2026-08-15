#!/usr/bin/env python3
"""Reconcile expected Phase 5 funding economics with broker-actual ledger rows."""

from __future__ import annotations

import argparse
import json
import os
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping, Sequence

from ati_shared_sdk.common.schemas import FundingLedgerEntryV1


TARGET = "okx-perpetual-demo-paper-1"


def _decimal(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("funding amount is not a decimal") from exc


def reconcile_funding(
    expected_rows: Sequence[Mapping[str, Any]],
    actual_rows: Sequence[Mapping[str, Any]],
    *,
    tolerance: Decimal = Decimal("0.00000001"),
) -> dict[str, Any]:
    if tolerance < 0:
        raise ValueError("tolerance must not be negative")
    actual = [FundingLedgerEntryV1.model_validate(row) for row in actual_rows]
    failures: list[str] = []
    actual_by_key: dict[tuple[str, str], FundingLedgerEntryV1] = {}
    for item in actual:
        key = (item.instrument_id, item.event_time)
        if item.execution_target_id != TARGET:
            failures.append(f"target_mismatch:{item.broker_ledger_id}")
        if item.source != "BROKER_ACTUAL":
            failures.append(f"source_not_broker_actual:{item.broker_ledger_id}")
        if key in actual_by_key:
            failures.append(f"duplicate_actual:{key[0]}:{key[1]}")
        actual_by_key[key] = item

    matched = 0
    total_expected = Decimal(0)
    total_actual = Decimal(0)
    expected_keys_seen: set[tuple[str, str]] = set()
    for row in expected_rows:
        instrument_id = str(row.get("instrumentId") or "").strip()
        event_time = str(row.get("eventTime") or "").strip()
        if not instrument_id or not event_time:
            failures.append("expected_identity_missing")
            continue
        expected_key = (instrument_id, event_time)
        if expected_key in expected_keys_seen:
            failures.append(f"duplicate_expected:{instrument_id}:{event_time}")
            continue
        expected_keys_seen.add(expected_key)
        expected_amount = _decimal(row.get("amountDecimal"))
        total_expected += expected_amount
        item = actual_by_key.get(expected_key)
        if item is None:
            failures.append(f"missing_actual:{instrument_id}:{event_time}")
            continue
        actual_amount = Decimal(item.amount_decimal)
        total_actual += actual_amount
        if abs(expected_amount - actual_amount) > tolerance:
            failures.append(f"amount_mismatch:{instrument_id}:{event_time}")
        expected_rate = row.get("fundingRateDecimal")
        if expected_rate is not None and _decimal(expected_rate) != Decimal(
            item.funding_rate_decimal
        ):
            failures.append(f"rate_mismatch:{instrument_id}:{event_time}")
        matched += 1

    for key in sorted(set(actual_by_key) - expected_keys_seen):
        failures.append(f"unexpected_actual:{key[0]}:{key[1]}")
        total_actual += Decimal(actual_by_key[key].amount_decimal)
    diff = total_actual - total_expected
    if abs(diff) > tolerance:
        failures.append("aggregate_amount_mismatch")
    return {
        "schemaVersion": "phase5-funding-reconciliation.v1",
        "decision": "PASS" if not failures else "FAIL",
        "executionTargetId": TARGET,
        "expectedCount": len(expected_rows),
        "actualCount": len(actual_rows),
        "matchedCount": matched,
        "expectedAmountDecimal": str(total_expected),
        "actualAmountDecimal": str(total_actual),
        "differenceDecimal": str(diff),
        "toleranceDecimal": str(tolerance),
        "failures": sorted(set(failures)),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected", type=Path, required=True)
    parser.add_argument("--actual", type=Path, required=True)
    parser.add_argument("--tolerance", default="0.00000001")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    result = reconcile_funding(
        json.loads(args.expected.read_text(encoding="utf-8")),
        json.loads(args.actual.read_text(encoding="utf-8")),
        tolerance=_decimal(args.tolerance),
    )
    rendered = json.dumps(result, indent=2, sort_keys=True)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
        os.chmod(args.output, 0o600)
    print(rendered)
    return 0 if result["decision"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
