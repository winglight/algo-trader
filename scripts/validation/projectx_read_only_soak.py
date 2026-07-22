#!/usr/bin/env python3
"""Fail-closed ProjectX read-only soak and evidence recorder.

This verifier talks only to a loopback Broker Runner endpoint. It never accepts
ProjectX credentials and never calls an order/position mutation endpoint.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen


RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MUTATION_COUNTERS = ("order_mutation", "position_mutation")


class ProjectXReadOnlyAcceptanceError(RuntimeError):
    """Raised when the read-only acceptance invariant is not satisfied."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _parse_utc(value: Any, *, field_name: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ProjectXReadOnlyAcceptanceError(f"{field_name} must be a UTC timestamp")
    text = value.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ProjectXReadOnlyAcceptanceError(
            f"{field_name} must be an ISO-8601 timestamp"
        ) from exc
    if parsed.tzinfo is None:
        raise ProjectXReadOnlyAcceptanceError(f"{field_name} must include a timezone")
    return parsed.astimezone(UTC)


def _mapping(value: Any, *, field_name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ProjectXReadOnlyAcceptanceError(f"{field_name} must be an object")
    return value


def _items(value: Any, *, field_name: str) -> list[Mapping[str, Any]]:
    if not isinstance(value, list) or any(not isinstance(item, Mapping) for item in value):
        raise ProjectXReadOnlyAcceptanceError(f"{field_name} must be an object array")
    return list(value)


def _nonnegative_int(value: Any, *, field_name: str) -> int:
    if isinstance(value, bool):
        raise ProjectXReadOnlyAcceptanceError(f"{field_name} must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ProjectXReadOnlyAcceptanceError(f"{field_name} must be an integer") from exc
    if parsed < 0:
        raise ProjectXReadOnlyAcceptanceError(f"{field_name} must be non-negative")
    return parsed


def _fingerprint(run_id: str, value: Any, *, namespace: str) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(f"{run_id}\0{namespace}\0{encoded}".encode()).hexdigest()
    return f"{namespace}_fp:{digest[:16]}"


@dataclass(frozen=True, slots=True)
class ReadOnlyObservation:
    observed_at: str
    connected_since: str
    reconciliation_sequence: int
    reconciled_at: str
    reconciliation_age_seconds: float
    account_fingerprint: str
    contract_fingerprint: str
    balance: float
    open_order_count: int
    position_count: int
    recent_trade_count: int
    mutation_call_count: int
    unexplained_difference_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "observedAt": self.observed_at,
            "connectedSince": self.connected_since,
            "reconciliationSequence": self.reconciliation_sequence,
            "reconciledAt": self.reconciled_at,
            "reconciliationAgeSeconds": self.reconciliation_age_seconds,
            "accountFingerprint": self.account_fingerprint,
            "contractFingerprint": self.contract_fingerprint,
            "balance": self.balance,
            "openOrderCount": self.open_order_count,
            "positionCount": self.position_count,
            "recentTradeCount": self.recent_trade_count,
            "mutationCallCount": self.mutation_call_count,
            "unexplainedDifferenceCount": self.unexplained_difference_count,
        }


def evaluate_snapshot(
    *,
    profiles: Any,
    readiness: Any,
    report: Any,
    run_id: str,
    now: datetime | None = None,
    initial_max_reconciliation_age_seconds: float | None = None,
) -> ReadOnlyObservation:
    observed_at = (now or _utc_now()).astimezone(UTC)
    profile_payload = _mapping(profiles, field_name="profiles")
    if profile_payload.get("active_profile_id") != "projectx_topstep":
        raise ProjectXReadOnlyAcceptanceError("projectx_topstep is not the active profile")
    profile_rows = _items(profile_payload.get("profiles"), field_name="profiles.profiles")
    active_rows = [item for item in profile_rows if item.get("profile_id") == "projectx_topstep"]
    if len(active_rows) != 1 or active_rows[0].get("active") is not True:
        raise ProjectXReadOnlyAcceptanceError("projectx_topstep active profile projection is invalid")
    if active_rows[0].get("execution_mode") != "read_only":
        raise ProjectXReadOnlyAcceptanceError("projectx_topstep execution mode is not read_only")

    ready_payload = _mapping(readiness, field_name="readiness")
    connection = _mapping(ready_payload.get("connection"), field_name="readiness.connection")
    if ready_payload.get("status") != "ready" or connection.get("connected") is not True:
        raise ProjectXReadOnlyAcceptanceError("ProjectX read-only adapter is not connected")
    if connection.get("adapter") != "projectx_topstep":
        raise ProjectXReadOnlyAcceptanceError("readiness adapter identity is not projectx_topstep")
    connected_since = _parse_utc(
        connection.get("connected_since", connection.get("connectedSince")),
        field_name="readiness.connection.connected_since",
    )
    if connected_since > observed_at + timedelta(seconds=5):
        raise ProjectXReadOnlyAcceptanceError("adapter connected_since is in the future")

    report_payload = _mapping(report, field_name="read-only report")
    if report_payload.get("schemaVersion") != 1:
        raise ProjectXReadOnlyAcceptanceError("unsupported read-only report schema")
    if report_payload.get("adapterId") != "projectx_topstep":
        raise ProjectXReadOnlyAcceptanceError("read-only report adapter identity mismatch")
    if report_payload.get("executionMode") != "read_only":
        raise ProjectXReadOnlyAcceptanceError("read-only report execution mode mismatch")
    if _nonnegative_int(
        report_payload.get("localSimulatedOrderCount"),
        field_name="localSimulatedOrderCount",
    ) != 0:
        raise ProjectXReadOnlyAcceptanceError("read-only mode created local simulated orders")

    account = _mapping(report_payload.get("account"), field_name="account")
    contract = _mapping(report_payload.get("activeContract"), field_name="activeContract")
    if account.get("canTrade") is not True or account.get("isVisible") is not True:
        raise ProjectXReadOnlyAcceptanceError("selected ProjectX account is not visible/tradable")
    try:
        balance = float(account.get("balance"))
    except (TypeError, ValueError) as exc:
        raise ProjectXReadOnlyAcceptanceError("account balance is invalid") from exc
    if not math.isfinite(balance):
        raise ProjectXReadOnlyAcceptanceError("account balance is not finite")
    if (
        contract.get("activeContract") is not True
        or contract.get("symbolId") != "F.US.MNQ"
        or float(contract.get("tickSize") or 0) != 0.25
        or float(contract.get("tickValue") or 0) != 0.5
    ):
        raise ProjectXReadOnlyAcceptanceError("active contract is not the expected MNQ contract")

    sequence = _nonnegative_int(
        report_payload.get("reconciliationSequence"),
        field_name="reconciliationSequence",
    )
    if sequence < 1:
        raise ProjectXReadOnlyAcceptanceError("no provider reconciliation has completed")
    reconciled_at = _parse_utc(
        report_payload.get("lastReconciledAt"), field_name="lastReconciledAt"
    )
    age = (observed_at - reconciled_at).total_seconds()
    if age < -5:
        raise ProjectXReadOnlyAcceptanceError("lastReconciledAt is in the future")
    age = max(age, 0.0)
    if initial_max_reconciliation_age_seconds is not None and age > initial_max_reconciliation_age_seconds:
        raise ProjectXReadOnlyAcceptanceError("initial provider reconciliation is stale")

    history = _items(
        report_payload.get("reconciliationHistory"),
        field_name="reconciliationHistory",
    )
    if not history:
        raise ProjectXReadOnlyAcceptanceError("reconciliation history is empty")
    unexplained = sum(
        _nonnegative_int(
            item.get("unexplainedDifferenceCount"),
            field_name="unexplainedDifferenceCount",
        )
        for item in history
    )
    if unexplained:
        raise ProjectXReadOnlyAcceptanceError("provider reconciliation has unexplained differences")

    call_counts = _mapping(
        report_payload.get("providerCallCounts"), field_name="providerCallCounts"
    )
    mutation_calls = sum(
        _nonnegative_int(call_counts.get(counter, 0), field_name=counter)
        for counter in MUTATION_COUNTERS
    )
    if mutation_calls:
        raise ProjectXReadOnlyAcceptanceError("read-only mode called a provider mutation API")

    open_orders = _items(report_payload.get("openOrders"), field_name="openOrders")
    positions = _items(report_payload.get("positions"), field_name="positions")
    trades = _items(report_payload.get("recentTrades"), field_name="recentTrades")
    account_identity = {"id": account.get("id"), "name": account.get("name")}
    contract_identity = {"id": contract.get("id"), "symbolId": contract.get("symbolId")}
    return ReadOnlyObservation(
        observed_at=observed_at.isoformat(),
        connected_since=connected_since.isoformat(),
        reconciliation_sequence=sequence,
        reconciled_at=reconciled_at.isoformat(),
        reconciliation_age_seconds=round(age, 3),
        account_fingerprint=_fingerprint(run_id, account_identity, namespace="account"),
        contract_fingerprint=_fingerprint(run_id, contract_identity, namespace="contract"),
        balance=balance,
        open_order_count=len(open_orders),
        position_count=len(positions),
        recent_trade_count=len(trades),
        mutation_call_count=mutation_calls,
        unexplained_difference_count=unexplained,
    )


@dataclass(slots=True)
class SoakSummary:
    run_id: str
    started_at: str
    polls: int = 0
    restart_count: int = 0
    minimum_reconciliation_sequence: int | None = None
    maximum_reconciliation_sequence: int | None = None
    maximum_reconciliation_age_seconds: float = 0.0
    account_fingerprint: str | None = None
    contract_fingerprint: str | None = None
    failures: list[str] = field(default_factory=list)

    def observe(self, current: ReadOnlyObservation, previous: ReadOnlyObservation | None) -> None:
        if self.account_fingerprint not in {None, current.account_fingerprint}:
            raise ProjectXReadOnlyAcceptanceError("selected ProjectX account changed during soak")
        if self.contract_fingerprint not in {None, current.contract_fingerprint}:
            raise ProjectXReadOnlyAcceptanceError("active MNQ contract changed during soak")
        restarted = previous is not None and (
            current.connected_since != previous.connected_since
            or current.reconciliation_sequence < previous.reconciliation_sequence
        )
        if restarted:
            self.restart_count += 1
            if _parse_utc(current.reconciled_at, field_name="reconciledAt") <= _parse_utc(
                previous.reconciled_at, field_name="previousReconciledAt"
            ):
                raise ProjectXReadOnlyAcceptanceError(
                    "reconciliation sequence reset without a newer provider snapshot"
                )
        self.polls += 1
        self.account_fingerprint = current.account_fingerprint
        self.contract_fingerprint = current.contract_fingerprint
        self.minimum_reconciliation_sequence = min(
            self.minimum_reconciliation_sequence
            if self.minimum_reconciliation_sequence is not None
            else current.reconciliation_sequence,
            current.reconciliation_sequence,
        )
        self.maximum_reconciliation_sequence = max(
            self.maximum_reconciliation_sequence or current.reconciliation_sequence,
            current.reconciliation_sequence,
        )
        self.maximum_reconciliation_age_seconds = max(
            self.maximum_reconciliation_age_seconds,
            current.reconciliation_age_seconds,
        )

    def payload(self, *, completed_at: str, status: str) -> dict[str, Any]:
        return {
            "schemaVersion": 1,
            "runId": self.run_id,
            "status": status,
            "startedAt": self.started_at,
            "completedAt": completed_at,
            "polls": self.polls,
            "restartCount": self.restart_count,
            "minimumReconciliationSequence": self.minimum_reconciliation_sequence,
            "maximumReconciliationSequence": self.maximum_reconciliation_sequence,
            "maximumReconciliationAgeSeconds": round(
                self.maximum_reconciliation_age_seconds, 3
            ),
            "accountFingerprint": self.account_fingerprint,
            "contractFingerprint": self.contract_fingerprint,
            "providerMutationCallCount": 0 if status == "passed" else None,
            "unexplainedDifferenceCount": 0 if status == "passed" else None,
            "failures": list(self.failures),
        }


class LoopbackClient:
    def __init__(self, base_url: str, *, timeout_seconds: float) -> None:
        parsed = urlparse(base_url)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}:
            raise ProjectXReadOnlyAcceptanceError(
                "ProjectX read-only soak only permits loopback HTTP endpoints"
            )
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds

    def get(self, path: str) -> Any:
        request = Request(
            f"{self.base_url}{path}",
            method="GET",
            headers={"Accept": "application/json"},
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                raw = response.read().decode("utf-8")
        except HTTPError as exc:
            raise ProjectXReadOnlyAcceptanceError(
                f"Broker Runner returned HTTP {exc.code} for {path}"
            ) from exc
        except (URLError, TimeoutError) as exc:
            raise ProjectXReadOnlyAcceptanceError(
                f"Broker Runner request failed for {path}"
            ) from exc
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ProjectXReadOnlyAcceptanceError(
                f"Broker Runner returned non-JSON for {path}"
            ) from exc


class EvidenceWriter:
    def __init__(self, root: Path, run_id: str) -> None:
        self.directory = root.expanduser().resolve() / run_id
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.directory, 0o700)
        self.events_path = self.directory / "evidence.jsonl"
        self.summary_path = self.directory / "summary.json"
        if not self.events_path.exists():
            self.events_path.touch(mode=0o600)
        os.chmod(self.events_path, 0o600)

    def event(self, event: str, payload: Mapping[str, Any]) -> None:
        record = {"timestamp": _utc_now().isoformat(), "event": event, "payload": dict(payload)}
        with self.events_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        os.chmod(self.events_path, 0o600)

    def summary(self, payload: Mapping[str, Any]) -> None:
        temporary = self.summary_path.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(dict(payload), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.chmod(temporary, 0o600)
        temporary.replace(self.summary_path)
        os.chmod(self.summary_path, 0o600)


def _validate_run_id(value: str) -> str:
    if not RUN_ID_PATTERN.fullmatch(value):
        raise ProjectXReadOnlyAcceptanceError(
            "run-id must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}"
        )
    return value


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8115")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--evidence-root", default="logs/projectx-read-only")
    parser.add_argument("--duration-seconds", type=float, required=True)
    parser.add_argument("--poll-interval-seconds", type=float, default=30.0)
    parser.add_argument("--http-timeout-seconds", type=float, default=15.0)
    parser.add_argument("--initial-max-reconciliation-age-seconds", type=float, default=300.0)
    parser.add_argument("--restart-grace-seconds", type=float, default=0.0)
    parser.add_argument("--require-restart", action="store_true")
    args = parser.parse_args(argv)
    args.run_id = _validate_run_id(args.run_id)
    LoopbackClient(args.base_url, timeout_seconds=args.http_timeout_seconds)
    if args.duration_seconds <= 0:
        raise ProjectXReadOnlyAcceptanceError("duration-seconds must be positive")
    if args.poll_interval_seconds <= 0 or args.http_timeout_seconds <= 0:
        raise ProjectXReadOnlyAcceptanceError("poll and HTTP timeouts must be positive")
    if args.initial_max_reconciliation_age_seconds <= 0:
        raise ProjectXReadOnlyAcceptanceError(
            "initial-max-reconciliation-age-seconds must be positive"
        )
    if args.restart_grace_seconds < 0:
        raise ProjectXReadOnlyAcceptanceError("restart-grace-seconds must be non-negative")
    if args.require_restart and args.restart_grace_seconds <= 0:
        raise ProjectXReadOnlyAcceptanceError(
            "require-restart requires a positive restart-grace-seconds value"
        )
    return args


def run(args: argparse.Namespace) -> int:
    client = LoopbackClient(args.base_url, timeout_seconds=args.http_timeout_seconds)
    writer = EvidenceWriter(Path(args.evidence_root), args.run_id)
    started = _utc_now()
    summary = SoakSummary(run_id=args.run_id, started_at=started.isoformat())
    previous: ReadOnlyObservation | None = None
    outage_started: float | None = None
    deadline = time.monotonic() + args.duration_seconds
    try:
        while True:
            try:
                observation = evaluate_snapshot(
                    profiles=client.get("/broker/profiles"),
                    readiness=client.get("/readyz"),
                    report=client.get("/broker/read-only/report"),
                    run_id=args.run_id,
                    initial_max_reconciliation_age_seconds=(
                        args.initial_max_reconciliation_age_seconds if previous is None else None
                    ),
                )
            except ProjectXReadOnlyAcceptanceError as exc:
                if previous is None or args.restart_grace_seconds <= 0:
                    raise
                if outage_started is None:
                    outage_started = time.monotonic()
                    writer.event("restart_outage_started", {"reason": str(exc)})
                outage_seconds = time.monotonic() - outage_started
                if outage_seconds > args.restart_grace_seconds:
                    raise ProjectXReadOnlyAcceptanceError(
                        f"adapter did not recover within restart grace: {exc}"
                    ) from exc
                time.sleep(min(args.poll_interval_seconds, args.restart_grace_seconds - outage_seconds))
                continue
            if outage_started is not None:
                writer.event(
                    "restart_outage_recovered",
                    {"outageSeconds": round(time.monotonic() - outage_started, 3)},
                )
                outage_started = None
            summary.observe(observation, previous)
            writer.event("read_only_observation", observation.to_dict())
            previous = observation
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(args.poll_interval_seconds, remaining))
        if args.require_restart and summary.restart_count < 1:
            raise ProjectXReadOnlyAcceptanceError(
                "required adapter restart was not observed during soak"
            )
        payload = summary.payload(completed_at=_utc_now().isoformat(), status="passed")
        writer.summary(payload)
        writer.event("soak_completed", payload)
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 0
    except ProjectXReadOnlyAcceptanceError as exc:
        summary.failures.append(str(exc))
        payload = summary.payload(completed_at=_utc_now().isoformat(), status="failed")
        writer.summary(payload)
        writer.event("soak_failed", payload)
        print(f"ProjectX read-only soak failed: {exc}", file=sys.stderr)
        return 2


def main(argv: Sequence[str] | None = None) -> int:
    try:
        return run(parse_args(argv))
    except ProjectXReadOnlyAcceptanceError as exc:
        print(f"ProjectX read-only soak failed: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
