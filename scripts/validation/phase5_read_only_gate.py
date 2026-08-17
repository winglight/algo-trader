#!/usr/bin/env python3
"""Record fail-closed Phase 5 public/private read-only gate evidence."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import urllib.error
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlencode, urlparse

from ati_shared_sdk.common.schemas import (
    BrokerReconciliationV1,
    FundingLedgerEntryV1,
    InstrumentRefV1,
    MarketDataObjectEnvelopeV1,
    PerpetualPositionRiskV1,
)

try:
    from scripts.validation.phase4_read_only_gate import (
        EvidenceWriter,
        GateFailure,
        LoopbackClient,
        _iso_now,
        _parse_time,
        _utc_now,
    )
except ModuleNotFoundError:
    from phase4_read_only_gate import (  # type: ignore[no-redef]
        EvidenceWriter,
        GateFailure,
        LoopbackClient,
        _iso_now,
        _parse_time,
        _utc_now,
    )


EXECUTION_TARGET = "okx-perpetual-demo-paper-1"
MARKET_TARGET = "okx-perpetual-demo-market-1"
INSTRUMENTS = {
    "crypto-perpetual:BTC-USDT:USDT:OKX",
    "crypto-perpetual:ETH-USDT:USDT:OKX",
}
MAX_AGES = {"mark": 5.0, "index": 10.0, "funding": 60.0}


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise GateFailure(message)


def _route(path: str, **params: str) -> str:
    return f"{path}?{urlencode(params)}" if params else path


def _schema_fields(model: type[Any], row: Mapping[str, Any]) -> dict[str, Any]:
    aliases = {field.alias or name for name, field in model.model_fields.items()}
    return {key: value for key, value in row.items() if key in aliases}


def _hash(value: Any) -> str:
    rendered = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(rendered.encode()).hexdigest()


@dataclass
class GateStats:
    started_at_utc: str
    samples: int = 0
    transient_failures: int = 0
    consecutive_failures: int = 0
    max_consecutive_failures: int = 0
    generations: set[int] = field(default_factory=set)
    reconciliation_generations: set[int] = field(default_factory=set)
    metadata_hashes: dict[str, str] = field(default_factory=dict)
    sequences: dict[str, int] = field(default_factory=dict)
    funding_schedule: dict[str, str] = field(default_factory=dict)
    max_ages: dict[str, float] = field(
        default_factory=lambda: {name: 0.0 for name in MAX_AGES}
    )

    def safe_summary(self) -> dict[str, Any]:
        return {
            "startedAtUtc": self.started_at_utc,
            "samples": self.samples,
            "transientFailures": self.transient_failures,
            "maxConsecutiveFailures": self.max_consecutive_failures,
            "generations": sorted(self.generations),
            "reconciliationGenerations": sorted(self.reconciliation_generations),
            "metadataHashes": self.metadata_hashes,
            "lastSequences": dict(sorted(self.sequences.items())),
            "fundingSchedule": dict(sorted(self.funding_schedule.items())),
            "maxAvailableAgeSeconds": {
                key: round(value, 3) for key, value in self.max_ages.items()
            },
        }


def validate_sample(
    *,
    gate: str,
    now: datetime,
    health: Mapping[str, Any],
    manifest: Mapping[str, Any],
    connection: Mapping[str, Any],
    metadata_rows: Sequence[Mapping[str, Any]],
    market_rows: Sequence[Mapping[str, Any]],
    reconciliation_row: Mapping[str, Any] | None = None,
    risk_rows: Sequence[Mapping[str, Any]] = (),
    funding_rows: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    _require(gate in {"gate-a", "gate-b"}, "unsupported Phase 5 gate")
    _require(health.get("status") == "ok", "Broker Runner health is not ok")
    _require(manifest.get("adapter_id") == "ccxt_crypto", "adapter identity changed")
    _require(manifest.get("environment") == "PAPER", "adapter is not PAPER")
    capabilities = manifest.get("capabilities")
    _require(isinstance(capabilities, Mapping), "manifest capabilities are missing")
    native = capabilities.get("native")
    _require(isinstance(native, Mapping), "manifest native capability is missing")
    _require(native.get("paperOnly") is True, "paper-only boundary failed")
    _require(native.get("live") is not True, "Live capability is enabled")
    _require(
        set(capabilities.get("asset_classes") or [])
        == {"CRYPTO_SPOT", "CRYPTO_PERPETUAL"},
        "unified crypto asset capability changed",
    )
    execution_targets = native.get("executionTargets")
    market_targets = native.get("marketDataTargets")
    policy = native.get("perpetualPolicy")
    _require(
        isinstance(execution_targets, Mapping)
        and execution_targets.get("CRYPTO_PERPETUAL") == EXECUTION_TARGET,
        "perpetual execution target changed",
    )
    _require(
        isinstance(market_targets, Mapping)
        and market_targets.get("CRYPTO_PERPETUAL") == MARKET_TARGET,
        "perpetual market-data target changed",
    )
    _require(
        isinstance(policy, Mapping)
        and policy.get("positionMode") == "ONE_WAY"
        and policy.get("marginMode") == "ISOLATED"
        and str(policy.get("fixedLeverage")) == "2",
        "perpetual execution policy changed",
    )

    diagnostics = connection.get("diagnostics")
    _require(connection.get("connected") is True, "unified adapter is disconnected")
    _require(isinstance(diagnostics, Mapping), "connection diagnostics are missing")
    _require(diagnostics.get("sandbox") is True, "sandbox is not enabled")
    _require(diagnostics.get("live") is False, "Live endpoint is enabled")
    contexts = diagnostics.get("contexts")
    context = contexts.get("CRYPTO_PERPETUAL") if isinstance(contexts, Mapping) else None
    _require(isinstance(context, Mapping), "perpetual target diagnostics are missing")
    _require(context.get("executionTargetId") == EXECUTION_TARGET, "diagnostic target changed")
    _require(context.get("marketDataTargetId") == MARKET_TARGET, "diagnostic market target changed")
    _require(context.get("state") == "trading_ready", "perpetual target is not ready")

    metadata: list[InstrumentRefV1] = []
    hashes: dict[str, str] = {}
    for row in metadata_rows:
        item = InstrumentRefV1.model_validate(_schema_fields(InstrumentRefV1, row))
        metadata.append(item)
        hashes[item.instrument_id] = str(row.get("metadataHash") or "")
        _require(str(item.asset_class) == "CRYPTO_PERPETUAL", "metadata asset class changed")
        _require(item.perpetual_contract_kind == "LINEAR", "contract is not linear")
        _require(item.settlement_currency == "USDT", "settlement currency changed")
        _require(bool(row.get("active")), "allowlisted perpetual market is inactive")
        _require(bool(hashes[item.instrument_id]), "metadata hash is missing")
    _require({item.instrument_id for item in metadata} == INSTRUMENTS, "instrument allowlist changed")

    objects = [
        MarketDataObjectEnvelopeV1.model_validate(
            _schema_fields(MarketDataObjectEnvelopeV1, row)
        )
        for row in market_rows
    ]
    ages: dict[str, float] = {name: 0.0 for name in MAX_AGES}
    seen: set[tuple[str, str]] = set()
    sequences: dict[str, int] = {}
    funding_schedule: dict[str, str] = {}
    for item in objects:
        _require(item.market_data_target_id == MARKET_TARGET, "market-data target changed")
        _require(item.instrument_id in INSTRUMENTS, "market-data instrument changed")
        _require(item.source == "OKX", "market-data source changed")
        _require(
            item.metadata_hash == hashes[item.instrument_id],
            "market-data metadata hash changed",
        )
        available_at = _parse_time(item.available_at)
        _require(
            available_at <= now + timedelta(seconds=1),
            f"future {item.object_type} availableAt",
        )
        age = max(0.0, (now - available_at).total_seconds())
        _require(age <= MAX_AGES[item.object_type], f"stale {item.object_type} data")
        key = f"{item.instrument_id}:{item.object_type}"
        _require(int(item.sequence or 0) > 0, f"invalid {item.object_type} sequence")
        sequences[key] = int(item.sequence or 0)
        if item.object_type == "funding":
            next_funding = _parse_time(str(item.payload.get("nextFundingTime") or ""))
            _require(next_funding > now, "next funding time is not in the future")
            _require(
                next_funding <= now + timedelta(hours=24),
                "next funding time is outside the reviewed window",
            )
            funding_schedule[item.instrument_id] = next_funding.isoformat().replace(
                "+00:00", "Z"
            )
        ages[item.object_type] = max(ages[item.object_type], age)
        seen.add((item.instrument_id, item.object_type))
    _require(
        seen == {(instrument, kind) for instrument in INSTRUMENTS for kind in MAX_AGES},
        "mark/index/funding coverage is incomplete",
    )

    result: dict[str, Any] = {
        "gate": gate,
        "generation": int(diagnostics.get("generation") or 0),
        "reconciliationGeneration": int(context.get("reconciliationGeneration") or 0),
        "metadataHashes": hashes,
        "sequences": sequences,
        "fundingSchedule": funding_schedule,
        "availableAgeSeconds": {key: round(value, 3) for key, value in ages.items()},
        "fundingBoundaryTimes": sorted(funding_schedule.values()),
    }

    if gate == "gate-b":
        _require(reconciliation_row is not None, "private reconciliation is missing")
        reconciliation = BrokerReconciliationV1.model_validate(reconciliation_row)
        _require(reconciliation.execution_target_id == EXECUTION_TARGET, "reconciliation target changed")
        risks = [PerpetualPositionRiskV1.model_validate(row) for row in risk_rows]
        funding = [FundingLedgerEntryV1.model_validate(row) for row in funding_rows]
        _require(
            all(item.execution_target_id == EXECUTION_TARGET for item in risks),
            "position-risk target changed",
        )
        _require(
            all(item.execution_target_id == EXECUTION_TARGET for item in funding),
            "funding-ledger target changed",
        )
        ledger_keys = {(item.execution_target_id, item.broker_ledger_id) for item in funding}
        _require(len(ledger_keys) == len(funding), "duplicate funding ledger entry")
        result["privateCounts"] = {
            "orderUpdates": len(reconciliation.order_updates),
            "fills": len(reconciliation.fills),
            "positions": len(reconciliation.positions),
            "balances": len(reconciliation.balances),
            "positionRisk": len(risks),
            "fundingLedger": len(funding),
        }
        result["fundingLedgerIds"] = sorted(item.broker_ledger_id for item in funding)
        result["accountStateHash"] = _hash(
            {
                "orders": sorted(
                    (
                        item.identity.broker_order_id,
                        item.instrument_id,
                        item.status,
                        item.cumulative_filled_decimal,
                        item.remaining_decimal,
                    )
                    for item in reconciliation.order_updates
                ),
                "fills": sorted(
                    (
                        item.broker_execution_id,
                        item.instrument_id,
                        item.quantity_decimal,
                        item.price_decimal,
                    )
                    for item in reconciliation.fills
                ),
                "positions": sorted(
                    (
                        item.instrument_id,
                        item.position_group_id,
                        item.quantity_decimal,
                        item.average_price_decimal,
                    )
                    for item in reconciliation.positions
                ),
                "balances": sorted(
                    (item.currency, item.balance_type, item.amount_decimal)
                    for item in reconciliation.balances
                ),
            }
        )
    return result


def _sample(client: LoopbackClient, gate: str) -> dict[str, Any]:
    health = client.request("/healthz")
    manifest = client.request("/broker/manifest")
    connection = client.request("/broker/connection")
    metadata = client.request(
        _route("/broker/v2/market-metadata", executionTargetId=EXECUTION_TARGET)
    )
    market = client.request(
        _route("/broker/v2/market-data-objects", marketDataTargetId=MARKET_TARGET)
    )
    kwargs: dict[str, Any] = {}
    if gate == "gate-b":
        kwargs = {
            "reconciliation_row": client.request(
                _route("/broker/v2/reconciliation", executionTargetId=EXECUTION_TARGET)
            ),
            "risk_rows": client.request(
                _route("/broker/v2/position-risk", executionTargetId=EXECUTION_TARGET)
            ),
            "funding_rows": client.request(
                _route("/broker/v2/funding-ledger", executionTargetId=EXECUTION_TARGET)
            ),
        }
    return validate_sample(
        gate=gate,
        now=_utc_now(),
        health=health,
        manifest=manifest,
        connection=connection,
        metadata_rows=metadata,
        market_rows=market,
        **kwargs,
    )


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gate", choices=("gate-a", "gate-b"), required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:8115")
    parser.add_argument("--evidence-root", default="logs/phase5")
    parser.add_argument("--duration-seconds", type=int, default=4 * 60 * 60)
    parser.add_argument("--interval-seconds", type=int, default=60)
    parser.add_argument("--request-timeout-seconds", type=float, default=30)
    parser.add_argument("--max-outage-seconds", type=int, default=120)
    args = parser.parse_args(argv)
    parsed = urlparse(args.base_url)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        parser.error("base URL must use loopback HTTP")
    if args.duration_seconds < 4 * 60 * 60:
        parser.error("Phase 5 Gate A/B requires at least four continuous hours")
    if args.interval_seconds <= 0:
        parser.error("interval must be positive")
    if args.max_outage_seconds < args.interval_seconds:
        parser.error("max outage must be at least one interval")
    if args.max_outage_seconds > 120:
        parser.error("Phase 5 gate outage threshold cannot exceed 120 seconds")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    writer = EvidenceWriter(Path(args.evidence_root), args.run_id)
    client = LoopbackClient(args.base_url, args.request_timeout_seconds)
    stats = GateStats(started_at_utc=_iso_now())
    started = time.monotonic()
    deadline = started + args.duration_seconds
    writer.event("phase5_gate_started", {"gate": args.gate, "durationSeconds": args.duration_seconds})
    try:
        while True:
            sample_started = time.monotonic()
            try:
                payload = _sample(client, args.gate)
                stats.generations.add(payload["generation"])
                stats.reconciliation_generations.add(payload["reconciliationGeneration"])
                hashes = payload["metadataHashes"]
                if stats.metadata_hashes and stats.metadata_hashes != hashes:
                    raise GateFailure("metadata hash changed during gate")
                stats.metadata_hashes = hashes
                for key, sequence in payload["sequences"].items():
                    if sequence < stats.sequences.get(key, 0):
                        raise GateFailure(f"market-data sequence regressed for {key}")
                    stats.sequences[key] = max(stats.sequences.get(key, 0), sequence)
                for instrument_id, boundary in payload["fundingSchedule"].items():
                    previous = stats.funding_schedule.get(instrument_id)
                    if previous is not None and _parse_time(boundary) < _parse_time(previous):
                        raise GateFailure(
                            f"funding schedule regressed for {instrument_id}"
                        )
                    stats.funding_schedule[instrument_id] = boundary
                for key, value in payload["availableAgeSeconds"].items():
                    stats.max_ages[key] = max(stats.max_ages[key], float(value))
                stats.samples += 1
                stats.consecutive_failures = 0
                writer.event("phase5_gate_sample", payload)
            except (GateFailure, OSError, ValueError, urllib.error.URLError) as exc:
                stats.transient_failures += 1
                stats.consecutive_failures += 1
                stats.max_consecutive_failures = max(
                    stats.max_consecutive_failures, stats.consecutive_failures
                )
                writer.event(
                    "phase5_gate_sample_failed",
                    {"type": type(exc).__name__, "message": str(exc)},
                )
                if stats.consecutive_failures * args.interval_seconds > args.max_outage_seconds:
                    raise GateFailure("maximum continuous gate outage exceeded") from exc
            if time.monotonic() >= deadline:
                break
            time.sleep(max(0.0, args.interval_seconds - (time.monotonic() - sample_started)))
        _require(stats.samples > 0, "gate completed without a valid sample")
        summary = {
            "decision": "PASS",
            "gate": args.gate,
            "completedAtUtc": _iso_now(),
            "durationSeconds": round(time.monotonic() - started, 3),
            **stats.safe_summary(),
        }
        writer.summary(summary)
        return 0
    except BaseException as exc:
        summary = {
            "decision": "FAIL",
            "gate": args.gate,
            "completedAtUtc": _iso_now(),
            "durationSeconds": round(time.monotonic() - started, 3),
            "failureType": type(exc).__name__,
            "failure": str(exc),
            **stats.safe_summary(),
        }
        writer.summary(summary)
        print(f"Phase 5 read-only gate failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
