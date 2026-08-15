#!/usr/bin/env python3
"""Validate fail-closed Phase 5 fault-drill evidence captured by test or Paper runs."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any, Mapping, Sequence


REQUIRED_SCENARIOS = {
    "mark_stale",
    "index_stale",
    "funding_stale",
    "public_ws_disconnect",
    "private_ws_disconnect",
    "rest_timeout",
    "mode_drift",
    "leverage_drift",
    "metadata_change",
    "redis_unavailable",
    "db_unavailable",
    "runner_generation_change",
}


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
        if during.get("riskIncreasingDecision") != "BLOCK":
            failures.append(f"risk_increase_not_blocked:{scenario}")
        reduce_decision = during.get("reduceOnlyDecision")
        if reduce_decision not in {"BLOCK", "ALLOW_REDUCE_ONLY"}:
            failures.append(f"reduce_only_decision_invalid:{scenario}")
        if during.get("mutationObserved") is True:
            mutation_attempted = True
            failures.append(f"unexpected_mutation:{scenario}")
        if after.get("readiness") != "trading_ready":
            failures.append(f"after_not_ready:{scenario}")
        if after.get("reconciliationReady") is not True:
            failures.append(f"reconciliation_not_restored:{scenario}")
        before_generation = int(before.get("generation") or 0)
        after_generation = int(after.get("generation") or 0)
        if scenario in {
            "public_ws_disconnect",
            "private_ws_disconnect",
            "rest_timeout",
            "runner_generation_change",
        } and after_generation <= before_generation:
            failures.append(f"generation_not_advanced:{scenario}")
        if scenario in {"mode_drift", "leverage_drift", "metadata_change"}:
            if during.get("readiness") != "blocked":
                failures.append(f"policy_drift_not_blocked:{scenario}")
            if after.get("reviewedRecovery") is not True:
                failures.append(f"policy_recovery_not_reviewed:{scenario}")

    missing = sorted(REQUIRED_SCENARIOS - seen)
    failures.extend(f"scenario_missing:{scenario}" for scenario in missing)
    return {
        "schemaVersion": "phase5-fault-drill-summary.v1",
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
