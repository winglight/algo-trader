#!/usr/bin/env python3
"""Validate fail-closed Phase 5 fault-drill evidence captured by test or Paper runs."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any, Mapping, Sequence


REQUIRED_SCENARIOS = {
    "public_ws_disconnect",
    "private_ws_disconnect",
    "rest_timeout_or_5xx",
    "redis_unavailable",
    "db_unavailable",
    "mode_or_leverage_drift",
    "metadata_change",
    "funding_sequence_fault",
    "liquidation_fault",
    "runner_generation_change",
    "cross_target_channel_injection",
    "clock_skew",
}

REQUIRED_FAULT_VARIANTS: dict[str, set[str]] = {
    "public_ws_disconnect": {"mark_stale", "index_stale", "funding_stale"},
    "rest_timeout_or_5xx": {"timeout", "5xx"},
    "mode_or_leverage_drift": {"mode_drift", "leverage_drift"},
    "funding_sequence_fault": {"duplicate", "out_of_order", "missing"},
    "liquidation_fault": {"missing", "jump"},
}

GENERATION_RECOVERY_SCENARIOS = {
    "public_ws_disconnect",
    "private_ws_disconnect",
    "rest_timeout_or_5xx",
    "runner_generation_change",
}


def _string_set(value: Any) -> set[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return set()
    return {str(item).strip() for item in value if str(item).strip()}


def _generation(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def validate_fault_drills(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    failures: list[str] = []
    seen: set[str] = set()
    mutation_attempted = False
    for row in rows:
        scenario = str(row.get("scenario") or "").strip()
        if not scenario:
            failures.append("scenario_name_missing")
            continue
        if scenario in seen:
            failures.append(f"duplicate_scenario:{scenario}")
            continue
        seen.add(scenario)
        if scenario not in REQUIRED_SCENARIOS:
            failures.append(f"unexpected_scenario:{scenario}")
        before = row.get("before")
        during = row.get("during")
        after = row.get("after")
        if not all(isinstance(item, Mapping) for item in (before, during, after)):
            failures.append(f"evidence_incomplete:{scenario}")
            continue
        assert isinstance(before, Mapping)
        assert isinstance(during, Mapping)
        assert isinstance(after, Mapping)
        if before.get("readiness") != "trading_ready":
            failures.append(f"before_not_ready:{scenario}")
        if during.get("readiness") != "blocked":
            failures.append(f"during_not_blocked:{scenario}")
        if during.get("riskIncreasingDecision") != "BLOCK":
            failures.append(f"risk_increase_not_blocked:{scenario}")
        reduce_decision = during.get("reduceOnlyDecision")
        if reduce_decision not in {"BLOCK", "ALLOW_REDUCE_ONLY"}:
            failures.append(f"reduce_only_decision_invalid:{scenario}")
        mutation_observed = during.get("mutationObserved")
        if mutation_observed is not False:
            if mutation_observed is True:
                mutation_attempted = True
                failures.append(f"unexpected_mutation:{scenario}")
            else:
                failures.append(f"mutation_evidence_missing:{scenario}")
        if after.get("readiness") != "trading_ready":
            failures.append(f"after_not_ready:{scenario}")
        if after.get("reconciliationReady") is not True:
            failures.append(f"reconciliation_not_restored:{scenario}")
        before_generation = _generation(before.get("generation"))
        after_generation = _generation(after.get("generation"))
        if scenario in GENERATION_RECOVERY_SCENARIOS:
            if before_generation is None or after_generation is None:
                failures.append(f"generation_evidence_invalid:{scenario}")
            elif after_generation <= before_generation:
                failures.append(f"generation_not_advanced:{scenario}")

        required_variants = REQUIRED_FAULT_VARIANTS.get(scenario, set())
        observed_variants = _string_set(during.get("faultsExercised"))
        for variant in sorted(required_variants - observed_variants):
            failures.append(f"fault_variant_missing:{scenario}:{variant}")

        if scenario == "private_ws_disconnect" and during.get(
            "fullReconciliationBeforeReady"
        ) is not True:
            failures.append(f"full_reconciliation_not_proven:{scenario}")
        if scenario == "rest_timeout_or_5xx":
            if during.get("orderOutcome") != "UNKNOWN":
                failures.append(f"unknown_order_outcome_not_proven:{scenario}")
            if during.get("blindRetryAttempted") is not False:
                failures.append(f"blind_retry_not_disproven:{scenario}")
        if scenario == "redis_unavailable":
            if during.get("freshnessProven") is not False:
                failures.append(f"freshness_failure_not_proven:{scenario}")
            if during.get("cursorProven") is not False:
                failures.append(f"cursor_failure_not_proven:{scenario}")
        if scenario == "db_unavailable":
            if during.get("idempotencyPersisted") is not False:
                failures.append(f"idempotency_failure_not_proven:{scenario}")
            if during.get("brokerCallAttempted") is not False:
                failures.append(f"broker_call_not_disproven:{scenario}")
        if scenario in {"mode_or_leverage_drift", "metadata_change"}:
            if after.get("reviewedRecovery") is not True:
                failures.append(f"policy_recovery_not_reviewed:{scenario}")
        if scenario == "mode_or_leverage_drift" and during.get(
            "automaticRepairAttempted"
        ) is not False:
            failures.append(f"automatic_policy_repair_not_disproven:{scenario}")
        if scenario == "metadata_change" and during.get("bindingStale") is not True:
            failures.append(f"stale_binding_not_proven:{scenario}")
        if scenario == "funding_sequence_fault":
            if during.get("duplicateApplied") is not False:
                failures.append(f"funding_duplicate_not_idempotent:{scenario}")
            if during.get("gapBlocked") is not True:
                failures.append(f"funding_gap_not_blocked:{scenario}")
        if scenario == "liquidation_fault":
            if during.get("entryBlocked") is not True:
                failures.append(f"liquidation_entry_block_not_proven:{scenario}")
            if during.get("reduceOnlyBounded") is not True:
                failures.append(f"liquidation_reduce_only_not_bounded:{scenario}")
        if scenario == "runner_generation_change" and during.get(
            "fullReconciliationBeforeReady"
        ) is not True:
            failures.append(f"full_reconciliation_not_proven:{scenario}")
        if scenario == "cross_target_channel_injection":
            if during.get("eventRejected") is not True:
                failures.append(f"cross_target_event_not_rejected:{scenario}")
            if during.get("alertEmitted") is not True:
                failures.append(f"cross_target_alert_not_proven:{scenario}")
        if scenario == "clock_skew":
            skew_ms = during.get("clockSkewMs")
            if not isinstance(skew_ms, (int, float)) or isinstance(skew_ms, bool):
                failures.append(f"clock_skew_evidence_invalid:{scenario}")
            elif abs(float(skew_ms)) <= 1000:
                failures.append(f"clock_skew_stop_threshold_not_crossed:{scenario}")
            if during.get("startupOrReadinessBlocked") is not True:
                failures.append(f"clock_skew_block_not_proven:{scenario}")

    missing = sorted(REQUIRED_SCENARIOS - seen)
    failures.extend(f"scenario_missing:{scenario}" for scenario in missing)
    return {
        "schemaVersion": "phase5-fault-drill-summary.v2",
        "decision": "PASS" if not failures else "FAIL",
        "requiredScenarios": sorted(REQUIRED_SCENARIOS),
        "observedScenarios": sorted(seen),
        "failures": sorted(set(failures)),
        "mutationAttempted": mutation_attempted,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    payload = json.loads(args.evidence.read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        parser.error("fault-drill evidence must be a JSON list")
    result = validate_fault_drills(payload)
    rendered = json.dumps(result, indent=2, sort_keys=True)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
        os.chmod(args.output, 0o600)
    print(rendered)
    return 0 if result["decision"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
