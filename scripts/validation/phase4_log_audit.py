#!/usr/bin/env python3
"""Audit a bounded Phase 4 log stream without exposing configured secrets."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO


_SECRET_NAMES = (
    "BROKER_RUNNER_CCXT_CRYPTO_API_KEY",
    "BROKER_RUNNER_CCXT_CRYPTO_SECRET",
    "BROKER_RUNNER_CCXT_CRYPTO_PASSPHRASE",
)
_SENSITIVE_HEADER = re.compile(
    r"(?i)\b(?:authorization|ok-access-(?:key|sign|passphrase))\b\s*[:=]"
)
_SIGNED_MATERIAL = re.compile(
    r"(?i)\b(?:signed[_ -]?query|request[_ -]?signature|signature)\b\s*[:=]"
)
_MUTATION_REQUEST = re.compile(
    r'"(?:POST|DELETE) /broker/(?:v2/orders(?:/cancel)?|orders/(?:stock|future|option|[^ ]+/(?:cancel|modify))) HTTP/'
)
_MUTATION_EVENT = re.compile(
    r"broker\.crypto\.(?:order_(?:submitted|cancelled|placed)|cancel_(?:submitted|completed))"
)
_ANOMALY_EVENTS = (
    "broker.crypto.order_unknown",
    "broker.crypto.balance_drift",
    "broker.crypto.rate_limited",
)


class LogAuditFailure(RuntimeError):
    """Raised when a bounded Phase 4 log audit fails closed."""


@dataclass
class AuditStats:
    lines: int = 0
    exact_secret_matches: int = 0
    sensitive_header_matches: int = 0
    signed_material_matches: int = 0
    mutation_requests: int = 0
    mutation_events: int = 0
    public_stream_retries: int = 0
    anomaly_events: dict[str, int] = field(
        default_factory=lambda: {event: 0 for event in _ANOMALY_EVENTS}
    )

    def summary(self) -> dict[str, object]:
        return {
            "lines": self.lines,
            "exactSecretMatches": self.exact_secret_matches,
            "sensitiveHeaderMatches": self.sensitive_header_matches,
            "signedMaterialMatches": self.signed_material_matches,
            "mutationRequests": self.mutation_requests,
            "mutationEvents": self.mutation_events,
            "publicStreamRetries": self.public_stream_retries,
            "anomalyEvents": self.anomaly_events,
        }


def _read_secrets(path_value: str) -> tuple[str, ...]:
    path = Path(path_value).resolve()
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise LogAuditFailure("Broker Runner env file must not be group/world accessible")
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        name, separator, value = line.partition("=")
        if separator and name in _SECRET_NAMES:
            values[name] = value.strip()
    missing = [name for name in _SECRET_NAMES if not values.get(name)]
    if missing:
        raise LogAuditFailure("Broker Runner env file is missing required Demo credentials")
    secrets = tuple(values[name] for name in _SECRET_NAMES)
    if any(len(value) < 8 for value in secrets):
        raise LogAuditFailure("configured Demo credential is too short for safe literal scanning")
    return secrets


def audit_stream(handle: TextIO, *, secrets: tuple[str, ...]) -> AuditStats:
    stats = AuditStats()
    for line in handle:
        stats.lines += 1
        stats.exact_secret_matches += sum(secret in line for secret in secrets)
        stats.sensitive_header_matches += bool(_SENSITIVE_HEADER.search(line))
        stats.signed_material_matches += bool(_SIGNED_MATERIAL.search(line))
        stats.mutation_requests += bool(_MUTATION_REQUEST.search(line))
        stats.mutation_events += bool(_MUTATION_EVENT.search(line))
        stats.public_stream_retries += "Broker stream iterator failed; retrying stream" in line
        for event in _ANOMALY_EVENTS:
            stats.anomaly_events[event] += event in line
    return stats


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file", default="config/broker_runner_service.env")
    parser.add_argument("--output")
    parser.add_argument("--expected-mutations", type=int, default=0)
    args = parser.parse_args()
    if args.expected_mutations < 0:
        parser.error("expected mutations must not be negative")
    return args


def _write_summary(path_value: str, summary: dict[str, object]) -> None:
    path = Path(path_value)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def main() -> int:
    args = _parse_args()
    try:
        stats = audit_stream(sys.stdin, secrets=_read_secrets(args.env_file))
        summary = stats.summary()
        failures: list[str] = []
        if stats.exact_secret_matches:
            failures.append("exact secret literal detected")
        if stats.sensitive_header_matches:
            failures.append("authentication header detected")
        if stats.signed_material_matches:
            failures.append("signed request material detected")
        mutation_count = stats.mutation_requests + stats.mutation_events
        if mutation_count != args.expected_mutations:
            failures.append("provider mutation count does not match the reviewed expectation")
        if any(stats.anomaly_events.values()):
            failures.append("broker anomaly event detected")
        summary["decision"] = "FAIL" if failures else "PASS"
        summary["failures"] = failures
        if args.output:
            _write_summary(args.output, summary)
        print(json.dumps(summary, sort_keys=True))
        return 1 if failures else 0
    except (OSError, LogAuditFailure) as exc:
        print(f"Phase 4 log audit failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
