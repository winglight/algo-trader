#!/usr/bin/env python3
"""Record fail-closed Phase 5 72-hour/funding-boundary soak evidence."""

from __future__ import annotations

import argparse
import sys
import time
import urllib.error
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlparse

try:
    from scripts.validation.phase4_read_only_gate import (
        EvidenceWriter,
        GateFailure,
        LoopbackClient,
        _iso_now,
        _parse_time,
    )
    from scripts.validation.phase5_read_only_gate import _sample
except ModuleNotFoundError:
    from phase4_read_only_gate import (  # type: ignore[no-redef]
        EvidenceWriter,
        GateFailure,
        LoopbackClient,
        _iso_now,
        _parse_time,
    )
    from phase5_read_only_gate import _sample  # type: ignore[no-redef]


@dataclass
class SoakStats:
    samples: int = 0
    transient_failures: int = 0
    consecutive_failures: int = 0
    max_consecutive_failures: int = 0
    generations: set[int] = field(default_factory=set)
    reconciliation_generations: set[int] = field(default_factory=set)
    last_reconciliation_generation: int | None = None
    last_reconciliation_advanced_monotonic: float | None = None
    max_reconciliation_stall_seconds: float = 0.0
    metadata_hashes: dict[str, str] = field(default_factory=dict)
    account_state_hash: str | None = None
    funding_ledger_ids: set[str] = field(default_factory=set)
    funding_boundary_times: set[str] = field(default_factory=set)

    def summary(self, *, started_at: datetime, completed_at: datetime) -> dict[str, Any]:
        crossed = sorted(
            value
            for value in self.funding_boundary_times
            if started_at < _parse_time(value) <= completed_at
        )
        return {
            "samples": self.samples,
            "transientFailures": self.transient_failures,
            "maxConsecutiveFailures": self.max_consecutive_failures,
            "generations": sorted(self.generations),
            "reconciliationGenerations": sorted(self.reconciliation_generations),
            "maxReconciliationStallSeconds": round(
                self.max_reconciliation_stall_seconds, 3
            ),
            "metadataHashes": self.metadata_hashes,
            "accountStateHash": self.account_state_hash,
            "fundingLedgerEntries": len(self.funding_ledger_ids),
            "fundingBoundariesCrossed": len(crossed),
            "fundingBoundaryTimes": crossed,
        }


def record_sample(
    stats: SoakStats,
    payload: dict[str, Any],
    *,
    observed_monotonic: float | None = None,
) -> None:
    observed = time.monotonic() if observed_monotonic is None else observed_monotonic
    hashes = dict(payload.get("metadataHashes") or {})
    if stats.metadata_hashes and hashes != stats.metadata_hashes:
        raise GateFailure("metadata hash changed during soak")
    stats.metadata_hashes = hashes
    account_hash = str(payload.get("accountStateHash") or "")
    if stats.account_state_hash and account_hash != stats.account_state_hash:
        raise GateFailure("orders, fills, positions, or balances drifted during soak")
    stats.account_state_hash = account_hash
    stats.generations.add(int(payload.get("generation") or 0))
    reconciliation_generation = int(payload.get("reconciliationGeneration") or 0)
    previous_generation = stats.last_reconciliation_generation
    if previous_generation is None or reconciliation_generation > previous_generation:
        stats.last_reconciliation_advanced_monotonic = observed
    else:
        if reconciliation_generation < previous_generation:
            raise GateFailure("reconciliation generation regressed")
        advanced_at = stats.last_reconciliation_advanced_monotonic
        if advanced_at is None:
            advanced_at = observed
            stats.last_reconciliation_advanced_monotonic = observed
        stall_seconds = max(0.0, observed - advanced_at)
        stats.max_reconciliation_stall_seconds = max(
            stats.max_reconciliation_stall_seconds, stall_seconds
        )
        if stall_seconds > 180:
            raise GateFailure(
                "reconciliation generation did not advance within 180 seconds"
            )
    stats.last_reconciliation_generation = reconciliation_generation
    stats.reconciliation_generations.add(reconciliation_generation)
    stats.funding_ledger_ids.update(payload.get("fundingLedgerIds") or [])
    stats.funding_boundary_times.update(payload.get("fundingBoundaryTimes") or [])
    stats.samples += 1


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:8115")
    parser.add_argument("--evidence-root", default="logs/phase5")
    parser.add_argument("--duration-seconds", type=int, default=72 * 60 * 60)
    parser.add_argument("--interval-seconds", type=int, default=60)
    parser.add_argument("--request-timeout-seconds", type=float, default=30)
    parser.add_argument("--max-outage-seconds", type=int, default=120)
    parser.add_argument("--minimum-funding-boundaries", type=int, default=6)
    args = parser.parse_args(argv)
    parsed = urlparse(args.base_url)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        parser.error("base URL must use loopback HTTP")
    if args.duration_seconds < 72 * 60 * 60:
        parser.error("Phase 5 soak requires at least 72 continuous hours")
    if args.interval_seconds <= 0:
        parser.error("interval must be positive")
    if args.max_outage_seconds < args.interval_seconds:
        parser.error("max outage must be at least one interval")
    if args.max_outage_seconds > 120:
        parser.error("Phase 5 soak outage threshold cannot exceed 120 seconds")
    if args.minimum_funding_boundaries < 6:
        parser.error("Phase 5 soak requires at least six funding boundaries")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    writer = EvidenceWriter(Path(args.evidence_root), args.run_id)
    client = LoopbackClient(args.base_url, args.request_timeout_seconds)
    stats = SoakStats()
    started_at = datetime.now(UTC)
    started = time.monotonic()
    deadline = started + args.duration_seconds
    writer.event(
        "phase5_soak_started",
        {
            "durationSeconds": args.duration_seconds,
            "minimumFundingBoundaries": args.minimum_funding_boundaries,
            "mutationExpected": False,
        },
    )
    try:
        while True:
            sample_started = time.monotonic()
            try:
                payload = _sample(client, "gate-b")
                record_sample(stats, payload)
                stats.consecutive_failures = 0
                writer.event("phase5_soak_sample", payload)
            except (GateFailure, OSError, ValueError, urllib.error.URLError) as exc:
                stats.transient_failures += 1
                stats.consecutive_failures += 1
                stats.max_consecutive_failures = max(
                    stats.max_consecutive_failures, stats.consecutive_failures
                )
                writer.event(
                    "phase5_soak_sample_failed",
                    {"type": type(exc).__name__, "message": str(exc)},
                )
                if stats.consecutive_failures * args.interval_seconds > args.max_outage_seconds:
                    raise GateFailure("maximum continuous soak outage exceeded") from exc
            if time.monotonic() >= deadline:
                break
            time.sleep(max(0.0, args.interval_seconds - (time.monotonic() - sample_started)))
        completed_at = datetime.now(UTC)
        safe = stats.summary(started_at=started_at, completed_at=completed_at)
        if stats.samples < 2:
            raise GateFailure("soak requires multiple valid samples")
        if safe["fundingBoundariesCrossed"] < args.minimum_funding_boundaries:
            raise GateFailure("minimum actual funding-boundary count was not reached")
        summary = {
            "decision": "PASS",
            "startedAtUtc": started_at.isoformat().replace("+00:00", "Z"),
            "completedAtUtc": completed_at.isoformat().replace("+00:00", "Z"),
            "durationSeconds": round(time.monotonic() - started, 3),
            "mutationAttempted": False,
            **safe,
        }
        writer.summary(summary)
        return 0
    except BaseException as exc:
        completed_at = datetime.now(UTC)
        summary = {
            "decision": "FAIL",
            "startedAtUtc": started_at.isoformat().replace("+00:00", "Z"),
            "completedAtUtc": _iso_now(),
            "durationSeconds": round(time.monotonic() - started, 3),
            "failureType": type(exc).__name__,
            "failure": str(exc),
            "mutationAttempted": False,
            **stats.summary(started_at=started_at, completed_at=completed_at),
        }
        writer.summary(summary)
        print(f"Phase 5 soak failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
