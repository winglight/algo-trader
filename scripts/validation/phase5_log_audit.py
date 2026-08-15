#!/usr/bin/env python3
"""Audit a bounded Phase 5 log stream for secrets, mutations, and target drift."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence, TextIO


SECRET_NAMES = (
    "BROKER_RUNNER_CCXT_CRYPTO_API_KEY",
    "BROKER_RUNNER_CCXT_CRYPTO_SECRET",
    "BROKER_RUNNER_CCXT_CRYPTO_PASSPHRASE",
)
SENSITIVE_HEADER = re.compile(
    r"(?i)\b(?:authorization|ok-access-(?:key|sign|passphrase))\b\s*[:=]"
)
SIGNED_MATERIAL = re.compile(
    r"(?i)\b(?:signed[_ -]?query|request[_ -]?signature|signature)\b\s*[:=]"
)
MUTATION = re.compile(
    r'(?i)(?:"(?:POST|DELETE) /broker/v2/orders|broker\.crypto\.(?:order|cancel)_)'
)
LIVE_ENABLEMENT = re.compile(
    r'(?i)(?:\bOKX_LIVE\s*=\s*true\b|"live"\s*:\s*true)'
)
PERPETUAL_INSTRUMENT = re.compile(r"crypto-perpetual:(?:BTC|ETH)-USDT:USDT:OKX")
PERPETUAL_TARGET = "okx-perpetual-demo-paper-1"
SPOT_TARGET = "okx-spot-demo-paper-1"
ANOMALIES = (
    "broker.crypto.order_unknown",
    "broker.crypto.balance_drift",
    "broker.crypto.unexplained_funding",
    "broker.crypto.position_drift",
    "broker.crypto.metadata_changed",
)


class LogAuditFailure(RuntimeError):
    pass


@dataclass
class AuditStats:
    lines: int = 0
    exact_secret_matches: int = 0
    sensitive_header_matches: int = 0
    signed_material_matches: int = 0
    live_enablement_matches: int = 0
    mutations: int = 0
    target_drift: int = 0
    anomaly_events: dict[str, int] = field(
        default_factory=lambda: {event: 0 for event in ANOMALIES}
    )

    def summary(self) -> dict[str, object]:
        return {
            "lines": self.lines,
            "exactSecretMatches": self.exact_secret_matches,
            "sensitiveHeaderMatches": self.sensitive_header_matches,
            "signedMaterialMatches": self.signed_material_matches,
            "liveEnablementMatches": self.live_enablement_matches,
            "mutations": self.mutations,
            "targetDrift": self.target_drift,
            "anomalyEvents": self.anomaly_events,
        }


def _read_secrets(path_value: str) -> tuple[str, ...]:
    path = Path(path_value).resolve()
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise LogAuditFailure("Broker Runner env file must be mode 0600")
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        name, separator, value = line.partition("=")
        if separator and name in SECRET_NAMES:
            values[name] = value.strip()
    missing = [name for name in SECRET_NAMES if not values.get(name)]
    if missing:
        raise LogAuditFailure("Runner env is missing required Demo credentials")
    secrets = tuple(values[name] for name in SECRET_NAMES)
    if any(len(value) < 8 for value in secrets):
        raise LogAuditFailure("credential is too short for safe literal scanning")
    return secrets


def audit_stream(handle: TextIO, *, secrets: tuple[str, ...]) -> AuditStats:
    stats = AuditStats()
    for line in handle:
        stats.lines += 1
        stats.exact_secret_matches += sum(secret in line for secret in secrets)
        stats.sensitive_header_matches += bool(SENSITIVE_HEADER.search(line))
        stats.signed_material_matches += bool(SIGNED_MATERIAL.search(line))
        stats.live_enablement_matches += bool(LIVE_ENABLEMENT.search(line))
        stats.mutations += bool(MUTATION.search(line))
        if PERPETUAL_INSTRUMENT.search(line) and SPOT_TARGET in line:
            stats.target_drift += 1
        if PERPETUAL_TARGET in line and "crypto-spot:" in line:
            stats.target_drift += 1
        for event in ANOMALIES:
            stats.anomaly_events[event] += event in line
    return stats


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", default="config/broker_runner_service.env")
    parser.add_argument("--output")
    parser.add_argument("--expected-mutations", type=int, default=0)
    args = parser.parse_args(argv)
    if args.expected_mutations < 0:
        parser.error("expected mutations must not be negative")
    try:
        stats = audit_stream(sys.stdin, secrets=_read_secrets(args.env_file))
        failures: list[str] = []
        if stats.exact_secret_matches:
            failures.append("exact secret literal detected")
        if stats.sensitive_header_matches:
            failures.append("authentication header detected")
        if stats.signed_material_matches:
            failures.append("signed request material detected")
        if stats.live_enablement_matches:
            failures.append("Live OKX enablement detected")
        if stats.mutations != args.expected_mutations:
            failures.append("mutation count does not match reviewed expectation")
        if stats.target_drift:
            failures.append("Spot/Perpetual target drift detected")
        if any(stats.anomaly_events.values()):
            failures.append("broker anomaly event detected")
        result = {
            **stats.summary(),
            "decision": "FAIL" if failures else "PASS",
            "failures": failures,
        }
        rendered = json.dumps(result, indent=2, sort_keys=True)
        if args.output:
            path = Path(args.output)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(rendered + "\n", encoding="utf-8")
            os.chmod(path, 0o600)
        print(rendered)
        return 1 if failures else 0
    except (OSError, LogAuditFailure) as exc:
        print(f"Phase 5 log audit failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
