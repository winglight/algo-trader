#!/usr/bin/env python3
"""Record target-scoped Phase 5 mark/index/funding Redis stream evidence."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import stat
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse

from ati_shared_sdk.common.schemas import MarketDataObjectEnvelopeV1

try:
    from scripts.validation.phase4_read_only_gate import (
        EvidenceWriter,
        GateFailure,
        _iso_now,
        _parse_time,
    )
except ModuleNotFoundError:
    from phase4_read_only_gate import (  # type: ignore[no-redef]
        EvidenceWriter,
        GateFailure,
        _iso_now,
        _parse_time,
    )


TARGET = "okx-perpetual-demo-market-1"
INSTRUMENTS = {
    "crypto-perpetual:BTC-USDT:USDT:OKX",
    "crypto-perpetual:ETH-USDT:USDT:OKX",
}
MAX_AGES = {"mark": 5.0, "index": 10.0, "funding": 60.0}
MAX_GAPS = {"mark": 5.0, "index": 10.0, "funding": 60.0}


@dataclass
class ObjectStats:
    counts: dict[str, int] = field(default_factory=dict)
    sequences: dict[str, int] = field(default_factory=dict)
    max_ages: dict[str, float] = field(
        default_factory=lambda: {name: 0.0 for name in MAX_AGES}
    )
    last_received: dict[str, float] = field(default_factory=dict)
    max_gaps: dict[str, float] = field(default_factory=dict)
    metadata_hashes: dict[str, str] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        return {
            "counts": dict(sorted(self.counts.items())),
            "lastSequences": dict(sorted(self.sequences.items())),
            "maxAvailableAgeSeconds": {
                key: round(value, 3) for key, value in self.max_ages.items()
            },
            "maxGapSeconds": {
                key: round(value, 3) for key, value in sorted(self.max_gaps.items())
            },
            "metadataHashes": dict(sorted(self.metadata_hashes.items())),
        }


def _decode(value: Any) -> Mapping[str, Any]:
    if isinstance(value, bytes):
        value = value.decode("utf-8")
    decoded = json.loads(value)
    if not isinstance(decoded, Mapping):
        raise GateFailure("market-data event is not an object")
    return decoded


def record_event(
    stats: ObjectStats,
    row: Mapping[str, Any],
    *,
    received_at: datetime,
    received_monotonic: float,
) -> None:
    if row.get("adapterId") != "ccxt_crypto":
        raise GateFailure("market-data adapter identity changed")
    aliases = {
        field.alias or name
        for name, field in MarketDataObjectEnvelopeV1.model_fields.items()
    }
    item = MarketDataObjectEnvelopeV1.model_validate(
        {key: value for key, value in row.items() if key in aliases}
    )
    if item.market_data_target_id != TARGET:
        raise GateFailure("market-data target changed")
    if item.instrument_id not in INSTRUMENTS:
        raise GateFailure("market-data instrument escaped allowlist")
    if item.source != "OKX":
        raise GateFailure("market-data source changed")
    previous_hash = stats.metadata_hashes.get(item.instrument_id)
    if previous_hash is not None and previous_hash != item.metadata_hash:
        raise GateFailure("market-data metadata hash changed during gate")
    stats.metadata_hashes[item.instrument_id] = str(item.metadata_hash)
    key = f"{item.instrument_id}:{item.object_type}"
    sequence = int(item.sequence or 0)
    if sequence <= stats.sequences.get(key, 0):
        raise GateFailure(f"market-data sequence regressed for {key}")
    available_at = _parse_time(item.available_at)
    if available_at > received_at + timedelta(seconds=1):
        raise GateFailure(f"future {item.object_type} availableAt")
    age = max(0.0, (received_at - available_at).total_seconds())
    if age > MAX_AGES[item.object_type]:
        raise GateFailure(f"stale {item.object_type} event for {item.instrument_id}")
    if item.object_type == "funding":
        next_funding = _parse_time(str(item.payload.get("nextFundingTime") or ""))
        if not received_at < next_funding <= received_at + timedelta(hours=24):
            raise GateFailure("next funding time is outside the reviewed future window")
    previous = stats.last_received.get(key)
    if previous is not None:
        stats.max_gaps[key] = max(
            stats.max_gaps.get(key, 0.0), received_monotonic - previous
        )
    stats.counts[key] = stats.counts.get(key, 0) + 1
    stats.sequences[key] = sequence
    stats.last_received[key] = received_monotonic
    stats.max_ages[item.object_type] = max(stats.max_ages[item.object_type], age)


def _redis_url(env_file: str) -> str:
    configured = os.environ.get("REDIS_URL", "").strip()
    if configured:
        value = configured
    else:
        path = Path(env_file).resolve()
        if stat.S_IMODE(path.stat().st_mode) & 0o077:
            raise GateFailure("Broker Runner env file must be mode 0600")
        value = ""
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("REDIS_URL="):
                value = line.partition("=")[2].strip()
                break
    parsed = urlparse(value)
    if parsed.scheme not in {"redis", "rediss"} or not parsed.hostname:
        raise GateFailure("REDIS_URL is missing or invalid")
    return value


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--channel", default="broker_runner.market_data_objects")
    parser.add_argument("--evidence-root", default="logs/phase5")
    parser.add_argument("--env-file", default="config/broker_runner_service.env")
    parser.add_argument("--duration-seconds", type=int, default=4 * 60 * 60)
    parser.add_argument("--progress-seconds", type=int, default=60)
    args = parser.parse_args(argv)
    if args.channel != "broker_runner.market_data_objects":
        parser.error("Phase 5 stream channel identity changed")
    if args.duration_seconds < 4 * 60 * 60:
        parser.error("Phase 5 public stream gate requires at least four continuous hours")
    if args.progress_seconds <= 0:
        parser.error("progress interval must be positive")
    return args


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    import redis.asyncio as redis

    writer = EvidenceWriter(Path(args.evidence_root), args.run_id)
    stats = ObjectStats()
    started_at_utc = _iso_now()
    started = time.monotonic()
    deadline = started + args.duration_seconds
    next_progress = started + args.progress_seconds
    required = {
        f"{instrument}:{kind}"
        for instrument in INSTRUMENTS
        for kind in MAX_AGES
    }
    client = redis.from_url(_redis_url(args.env_file), decode_responses=False)
    pubsub = client.pubsub()
    await pubsub.subscribe(args.channel)
    writer.event(
        "phase5_public_stream_started",
        {"channel": args.channel, "durationSeconds": args.duration_seconds},
    )
    try:
        while time.monotonic() < deadline:
            message = await pubsub.get_message(
                ignore_subscribe_messages=True, timeout=1.0
            )
            now_monotonic = time.monotonic()
            if message is not None:
                record_event(
                    stats,
                    _decode(message.get("data")),
                    received_at=datetime.now(UTC),
                    received_monotonic=now_monotonic,
                )
            for key in required:
                kind = key.rsplit(":", 1)[1]
                last_received = stats.last_received.get(key, started)
                if now_monotonic - last_received > MAX_GAPS[kind]:
                    raise GateFailure(f"market-data liveness threshold exceeded: {key}")
            if now_monotonic >= next_progress:
                writer.event("phase5_public_stream_progress", stats.summary())
                next_progress = now_monotonic + args.progress_seconds
        missing = sorted(required - set(stats.counts))
        if missing:
            raise GateFailure("stream coverage incomplete: " + ", ".join(missing))
        if any(stats.counts[key] < 2 for key in required):
            raise GateFailure("each market-data object requires at least two events")
        excessive_gaps = sorted(
            key
            for key, gap in stats.max_gaps.items()
            if gap > MAX_GAPS[key.rsplit(":", 1)[1]]
        )
        if excessive_gaps:
            raise GateFailure(
                "market-data continuity threshold exceeded: "
                + ", ".join(excessive_gaps)
            )
        summary = {
            "decision": "PASS",
            "startedAtUtc": started_at_utc,
            "completedAtUtc": _iso_now(),
            "durationSeconds": round(time.monotonic() - started, 3),
            "channel": args.channel,
            **stats.summary(),
        }
        writer.summary(summary)
        return summary
    except BaseException as exc:
        summary = {
            "decision": "FAIL",
            "completedAtUtc": _iso_now(),
            "durationSeconds": round(time.monotonic() - started, 3),
            "failureType": type(exc).__name__,
            "failure": str(exc),
            **stats.summary(),
        }
        writer.summary(summary)
        raise
    finally:
        await pubsub.unsubscribe(args.channel)
        await pubsub.close()
        await client.close()


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        asyncio.run(_run(args))
        return 0
    except BaseException as exc:
        print(f"Phase 5 public stream gate failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
