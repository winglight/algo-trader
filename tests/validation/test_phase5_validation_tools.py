from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import StringIO

import pytest

from scripts.validation.phase4_read_only_gate import GateFailure
from scripts.validation.phase5_account_policy_gate import _flat_baseline, _policy_row
from scripts.validation.phase5_fault_drill import (
    REQUIRED_SCENARIOS,
    validate_fault_drills,
)
from scripts.validation.phase5_funding_reconciliation import reconcile_funding
from scripts.validation.phase5_log_audit import audit_stream
from scripts.validation.phase5_offline_acceptance import validate as validate_offline
from scripts.validation.phase5_public_stream_gate import ObjectStats, record_event
from scripts.validation.phase5_read_only_gate import validate_sample
from scripts.validation.phase5_soak import SoakStats, record_sample


INSTRUMENTS = (
    "crypto-perpetual:BTC-USDT:USDT:OKX",
    "crypto-perpetual:ETH-USDT:USDT:OKX",
)


def _time(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _manifest() -> dict[str, object]:
    return {
        "adapter_id": "ccxt_crypto",
        "environment": "PAPER",
        "capabilities": {
            "asset_classes": ["CRYPTO_SPOT", "CRYPTO_PERPETUAL"],
            "native": {
                "paperOnly": True,
                "executionTargets": {
                    "CRYPTO_SPOT": "okx-spot-demo-paper-1",
                    "CRYPTO_PERPETUAL": "okx-perpetual-demo-paper-1",
                },
                "marketDataTargets": {
                    "CRYPTO_SPOT": "okx-spot-demo-market-1",
                    "CRYPTO_PERPETUAL": "okx-perpetual-demo-market-1",
                },
                "perpetualPolicy": {
                    "positionMode": "ONE_WAY",
                    "marginMode": "ISOLATED",
                    "fixedLeverage": 2,
                },
            },
        },
    }


def _connection() -> dict[str, object]:
    return {
        "connected": True,
        "diagnostics": {
            "sandbox": True,
            "live": False,
            "generation": 2,
            "contexts": {
                "CRYPTO_PERPETUAL": {
                    "executionTargetId": "okx-perpetual-demo-paper-1",
                    "marketDataTargetId": "okx-perpetual-demo-market-1",
                    "state": "trading_ready",
                    "reconciliationGeneration": 4,
                    "reconciliationReady": True,
                }
            },
        },
    }


def _metadata() -> list[dict[str, object]]:
    rows = []
    for instrument_id in INSTRUMENTS:
        base = instrument_id.split(":", 1)[1].split("-", 1)[0]
        rows.append(
            {
                "schemaVersion": "instrument.v1",
                "instrumentId": instrument_id,
                "assetClass": "CRYPTO_PERPETUAL",
                "displaySymbol": f"{base}/USDT:USDT",
                "rootSymbol": base,
                "venue": "OKX",
                "baseCurrency": base,
                "quoteCurrency": "USDT",
                "settlementCurrency": "USDT",
                "perpetualContractKind": "LINEAR",
                "contractMultiplier": "0.001",
                "tickSize": "0.1",
                "quantityStep": "1",
                "minimumQuantity": "1",
                "tradingCalendarId": "CRYPTO_24X7",
                "valuationPolicyId": "crypto.perpetual.linear.usdt.v1",
                "metadataVersion": 1,
                "metadataHash": ("a" if base == "BTC" else "b") * 64,
                "active": True,
            }
        )
    return rows


def _market(now: datetime) -> list[dict[str, object]]:
    rows = []
    sequence = 0
    for instrument_id in INSTRUMENTS:
        base = instrument_id.split(":", 1)[1].split("-", 1)[0]
        for kind in ("mark", "index", "funding"):
            sequence += 1
            payload = {
                "mark": {"markPriceDecimal": "60000"},
                "index": {"indexPriceDecimal": "59990"},
                "funding": {
                    "fundingRateDecimal": "0.0001",
                    "nextFundingTime": _time(now + timedelta(hours=8)),
                },
            }[kind]
            rows.append(
                {
                    "schemaVersion": "market-data-object-envelope.v1",
                    "instrumentId": instrument_id,
                    "marketDataTargetId": "okx-perpetual-demo-market-1",
                    "source": "OKX",
                    "metadataHash": ("a" if base == "BTC" else "b") * 64,
                    "objectType": kind,
                    "objectSchemaVersion": f"market-data.{kind}.v1",
                    "sequence": sequence,
                    "eventTime": _time(now),
                    "availableAt": _time(now),
                    "observedAt": _time(now),
                    "payload": payload,
                }
            )
    return rows


def _actual_funding(now: datetime) -> dict[str, object]:
    return {
        "schemaVersion": "funding-ledger-entry.v1",
        "fundingEntryId": "funding:target:bill-1",
        "brokerLedgerId": "bill-1",
        "accountId": "okx-demo-perpetual",
        "executionTargetId": "okx-perpetual-demo-paper-1",
        "instrumentId": INSTRUMENTS[0],
        "positionGroupId": "phase5-paper",
        "signedContractsDecimal": "10",
        "markNotionalDecimal": "600",
        "fundingRateDecimal": "0.0001",
        "amountDecimal": "-0.06",
        "currency": "USDT",
        "source": "BROKER_ACTUAL",
        "eventTime": _time(now),
        "availableAt": _time(now),
        "reconciledAt": _time(now),
    }


def test_read_only_gate_accepts_complete_target_scoped_snapshot_and_fails_stale() -> None:
    now = datetime(2026, 8, 15, 12, 0, tzinfo=UTC)
    result = validate_sample(
        gate="gate-b",
        now=now,
        health={"status": "ok"},
        manifest=_manifest(),
        connection=_connection(),
        metadata_rows=_metadata(),
        market_rows=_market(now),
        reconciliation_row={
            "schemaVersion": "broker-reconciliation.v1",
            "executionTargetId": "okx-perpetual-demo-paper-1",
            "orderUpdates": [],
            "fills": [],
            "positions": [],
            "balances": [],
        },
        risk_rows=[],
        funding_rows=[_actual_funding(now)],
    )
    assert result["privateCounts"]["fundingLedger"] == 1
    assert result["reconciliationGeneration"] == 4

    with pytest.raises(GateFailure, match="stale mark"):
        validate_sample(
            gate="gate-a",
            now=now,
            health={"status": "ok"},
            manifest=_manifest(),
            connection=_connection(),
            metadata_rows=_metadata(),
            market_rows=_market(now - timedelta(minutes=2)),
        )


def test_offline_acceptance_rejects_market_metadata_provenance_drift(tmp_path) -> None:
    now = datetime(2026, 8, 15, 12, 0, tzinfo=UTC)
    artifacts = {
        "manifest.json": _manifest(),
        "market_metadata.json": _metadata(),
        "market_data_objects.json": _market(now),
        "reconciliation.json": {
            "schemaVersion": "broker-reconciliation.v1",
            "executionTargetId": "okx-perpetual-demo-paper-1",
            "orderUpdates": [],
            "fills": [],
            "positions": [],
            "balances": [],
        },
        "position_risk.json": [],
        "funding_ledger.json": [_actual_funding(now)],
    }
    for name, payload in artifacts.items():
        (tmp_path / name).write_text(json.dumps(payload), encoding="utf-8")

    assert validate_offline(tmp_path)["status"] == "PASS"
    changed = _market(now)
    changed[0]["metadataHash"] = "f" * 64
    (tmp_path / "market_data_objects.json").write_text(
        json.dumps(changed), encoding="utf-8"
    )

    result = validate_offline(tmp_path)
    assert result["status"] == "FAIL"
    assert any("metadata_mismatch" in item for item in result["failures"])


def test_funding_reconciliation_is_decimal_exact_and_target_scoped() -> None:
    now = datetime(2026, 8, 15, 12, 0, tzinfo=UTC)
    actual = _actual_funding(now)
    expected = [
        {
            "instrumentId": INSTRUMENTS[0],
            "eventTime": _time(now),
            "fundingRateDecimal": "0.0001",
            "amountDecimal": "-0.06",
        }
    ]
    assert reconcile_funding(expected, [actual])["decision"] == "PASS"
    expected[0]["amountDecimal"] = "-0.05"
    result = reconcile_funding(expected, [actual], tolerance=Decimal("0"))
    assert result["decision"] == "FAIL"
    assert "aggregate_amount_mismatch" in result["failures"]


def _fault_drill_row(scenario: str) -> dict[str, object]:
    during: dict[str, object] = {
        "readiness": "blocked",
        "riskIncreasingDecision": "BLOCK",
        "reduceOnlyDecision": "BLOCK",
        "mutationObserved": False,
    }
    scenario_evidence: dict[str, dict[str, object]] = {
        "public_ws_disconnect": {
            "faultsExercised": ["mark_stale", "index_stale", "funding_stale"]
        },
        "private_ws_disconnect": {"fullReconciliationBeforeReady": True},
        "rest_timeout_or_5xx": {
            "faultsExercised": ["timeout", "5xx"],
            "orderOutcome": "UNKNOWN",
            "blindRetryAttempted": False,
        },
        "redis_unavailable": {"freshnessProven": False, "cursorProven": False},
        "db_unavailable": {
            "idempotencyPersisted": False,
            "brokerCallAttempted": False,
        },
        "mode_or_leverage_drift": {
            "faultsExercised": ["mode_drift", "leverage_drift"],
            "automaticRepairAttempted": False,
        },
        "metadata_change": {"bindingStale": True},
        "funding_sequence_fault": {
            "faultsExercised": ["duplicate", "out_of_order", "missing"],
            "duplicateApplied": False,
            "gapBlocked": True,
        },
        "liquidation_fault": {
            "faultsExercised": ["missing", "jump"],
            "entryBlocked": True,
            "reduceOnlyBounded": True,
        },
        "runner_generation_change": {"fullReconciliationBeforeReady": True},
        "cross_target_channel_injection": {
            "eventRejected": True,
            "alertEmitted": True,
        },
        "clock_skew": {
            "clockSkewMs": 1001,
            "startupOrReadinessBlocked": True,
        },
    }
    during.update(scenario_evidence[scenario])
    return {
        "scenario": scenario,
        "before": {"readiness": "trading_ready", "generation": 1},
        "during": during,
        "after": {
            "readiness": "trading_ready",
            "reconciliationReady": True,
            "generation": 2,
            "reviewedRecovery": True,
        },
    }


def test_fault_drill_validator_requires_fail_closed_recovery_evidence() -> None:
    rows = [_fault_drill_row(scenario) for scenario in REQUIRED_SCENARIOS]
    result = validate_fault_drills(rows)
    assert result["decision"] == "PASS"
    assert result["schemaVersion"] == "phase5-fault-drill-summary.v2"
    assert validate_fault_drills(rows[:-1])["decision"] == "FAIL"


def test_fault_drill_validator_rejects_missing_grouped_variants() -> None:
    rows = [_fault_drill_row(scenario) for scenario in REQUIRED_SCENARIOS]
    rest = next(row for row in rows if row["scenario"] == "rest_timeout_or_5xx")
    rest_during = rest["during"]
    assert isinstance(rest_during, dict)
    rest_during["faultsExercised"] = ["timeout"]
    result = validate_fault_drills(rows)
    assert result["decision"] == "FAIL"
    assert "fault_variant_missing:rest_timeout_or_5xx:5xx" in result["failures"]


def test_fault_drill_validator_rejects_unsafe_db_and_channel_evidence() -> None:
    rows = [_fault_drill_row(scenario) for scenario in REQUIRED_SCENARIOS]
    db = next(row for row in rows if row["scenario"] == "db_unavailable")
    db_during = db["during"]
    assert isinstance(db_during, dict)
    db_during["brokerCallAttempted"] = True
    injected = next(
        row for row in rows if row["scenario"] == "cross_target_channel_injection"
    )
    injected_during = injected["during"]
    assert isinstance(injected_during, dict)
    injected_during["alertEmitted"] = False
    clock = next(row for row in rows if row["scenario"] == "clock_skew")
    clock_during = clock["during"]
    assert isinstance(clock_during, dict)
    del clock_during["mutationObserved"]
    result = validate_fault_drills(rows)
    assert result["decision"] == "FAIL"
    assert "broker_call_not_disproven:db_unavailable" in result["failures"]
    assert (
        "cross_target_alert_not_proven:cross_target_channel_injection"
        in result["failures"]
    )
    assert "mutation_evidence_missing:clock_skew" in result["failures"]


def test_log_and_stream_auditors_detect_target_or_secret_drift() -> None:
    safe = audit_stream(
        StringIO(
            '{"instrumentId":"crypto-perpetual:BTC-USDT:USDT:OKX",'
            '"executionTargetId":"okx-perpetual-demo-paper-1"}\n'
        ),
        secrets=("demo-key-123", "demo-secret-123", "demo-pass-123"),
    )
    assert safe.target_drift == 0
    unsafe = audit_stream(
        StringIO("demo-secret-123 crypto-perpetual:BTC-USDT:USDT:OKX okx-spot-demo-paper-1\n"),
        secrets=("demo-key-123", "demo-secret-123", "demo-pass-123"),
    )
    assert unsafe.exact_secret_matches == 1
    assert unsafe.target_drift == 1

    now = datetime(2026, 8, 15, 12, 0, tzinfo=UTC)
    row = {**_market(now)[0], "adapterId": "ccxt_crypto"}
    stats = ObjectStats()
    record_event(stats, row, received_at=now, received_monotonic=1.0)
    row["sequence"] = 7
    record_event(stats, row, received_at=now, received_monotonic=2.0)
    with pytest.raises(GateFailure, match="sequence regressed"):
        record_event(stats, row, received_at=now, received_monotonic=3.0)

    changed_hash = {**row, "sequence": 8, "metadataHash": "f" * 64}
    with pytest.raises(GateFailure, match="metadata hash changed"):
        record_event(
            stats,
            changed_hash,
            received_at=now,
            received_monotonic=4.0,
        )


def test_soak_sample_allows_sampling_race_but_blocks_180_second_reconciliation_stall() -> None:
    stats = SoakStats()
    base = {
        "metadataHashes": {"a": "hash"},
        "accountStateHash": "state",
        "generation": 1,
        "reconciliationGeneration": 1,
        "fundingLedgerIds": ["bill-1"],
        "fundingBoundaryTimes": ["2026-08-15T16:00:00Z"],
    }
    record_sample(stats, base, observed_monotonic=0)
    record_sample(stats, {**base, "reconciliationGeneration": 2}, observed_monotonic=60)
    record_sample(stats, {**base, "reconciliationGeneration": 2}, observed_monotonic=120)
    record_sample(stats, {**base, "reconciliationGeneration": 2}, observed_monotonic=240)
    with pytest.raises(GateFailure, match="within 180 seconds"):
        record_sample(
            stats,
            {**base, "reconciliationGeneration": 2},
            observed_monotonic=241,
        )


def test_soak_sample_rejects_reconciliation_generation_regression() -> None:
    stats = SoakStats()
    base = {
        "metadataHashes": {"a": "hash"},
        "accountStateHash": "state",
        "generation": 1,
        "reconciliationGeneration": 2,
        "fundingLedgerIds": [],
        "fundingBoundaryTimes": [],
    }
    record_sample(stats, base, observed_monotonic=0)
    with pytest.raises(GateFailure, match="regressed"):
        record_sample(
            stats,
            {**base, "reconciliationGeneration": 1},
            observed_monotonic=1,
        )


def test_account_policy_gate_requires_flat_account_and_exact_policy() -> None:
    assert _flat_baseline([{"contracts": "0"}], []) == {
        "positionsObserved": 1,
        "nonFlatPositions": 0,
        "openOrders": 0,
    }
    with pytest.raises(GateFailure, match="flat"):
        _flat_baseline([{"contracts": "0.01"}], [])
    with pytest.raises(GateFailure, match="zero open"):
        _flat_baseline([], [{"id": "safe-redacted-id"}])

    assert _policy_row(
        {"hedged": False},
        {"marginMode": "isolated", "longLeverage": 2, "shortLeverage": 2},
    )["matches"] is True
    assert _policy_row(
        {"hedged": False},
        {"marginMode": "isolated", "longLeverage": 3, "shortLeverage": 3},
    )["matches"] is False
