#!/usr/bin/env python3
"""Record continuous, redacted Phase 4 public stream evidence from Redis."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import stat
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import redis.asyncio as redis

try:
    from scripts.validation.phase4_read_only_gate import (
        EvidenceWriter,
        GateFailure,
        _iso_now,
        _parse_time,
    )
except ModuleNotFoundError:  # Direct execution adds scripts/validation to sys.path.
    from phase4_read_only_gate import (  # type: ignore[no-redef]
        EvidenceWriter,
        GateFailure,
        _iso_now,
        _parse_time,
    )


_STREAM_TYPES = {
    "ticker": "realtime_price",
    "trade": "tick_by_tick",
    "bar": "historical_bars",
}
_MAX_GAP_SECONDS = {
    "ticker": 120.0,
    "trade": 120.0,
    "bar": 180.0,
}
_MAX_PAYLOAD_AGE_SECONDS = {
    "ticker": 120.0,
    "trade": 120.0,
    # OKX timestamps a live 5-minute candle at its opening boundary. Its age
    # therefore legitimately approaches 300 seconds while updates continue.
    "bar": 360.0,
}
_CONTINUOUS_LIVENESS_KINDS = {"ticker", "bar"}
_LABEL_PATTERN = re.compile(r"^(BTC|ETH)/USDT:(ticker|trade|bar)$")
_CHANNEL_PATTERN = re.compile(r"^broker_runner\.stream\.[0-9a-f]{32}$")


@dataclass
class StreamStats:
    label: str
    channel: str
    count: int = 0
    first_at_utc: str | None = None
    last_at_utc: str | None = None
    last_received_monotonic: float | None = None
    last_sequence: int = 0
    max_gap_seconds: float = 0.0
    max_payload_age_seconds: float = 0.0

    @property
    def kind(self) -> str:
        return self.label.rsplit(":", 1)[1]

    def safe_summary(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "count": self.count,
            "firstAtUtc": self.first_at_utc,
            "lastAtUtc": self.last_at_utc,
            "lastSequence": self.last_sequence,
            "maxGapSeconds": round(self.max_gap_seconds, 3),
            "maxPayloadAgeSeconds": round(self.max_payload_age_seconds, 3),
        }


def _parse_stream(value: str) -> tuple[str, str]:
    label, separator, channel = value.partition("=")
    if not separator or not _LABEL_PATTERN.fullmatch(label):
        raise argparse.ArgumentTypeError("stream must use BTC/USDT|ETH/USDT:ticker|trade|bar=channel")
    if not _CHANNEL_PATTERN.fullmatch(channel):
        raise argparse.ArgumentTypeError("stream channel is not a Broker Runner stream channel")
    return label, channel


def _payload_time(kind: str, payload: dict[str, Any]) -> datetime | None:
    field = "timestamp" if kind == "ticker" else "time"
    value = payload.get(field)
    if value in (None, ""):
        return None
    return _parse_time(value)


def _decode_message(value: Any) -> dict[str, Any]:
    if isinstance(value, bytes):
        value = value.decode("utf-8")
    decoded = json.loads(value)
    if not isinstance(decoded, dict):
        raise GateFailure("stream envelope is not an object")
    return decoded


def _record_message(
    stat: StreamStats,
    envelope: dict[str, Any],
    *,
    received_monotonic: float,
    received_at: datetime,
) -> None:
    expected_type = _STREAM_TYPES[stat.kind]
    if envelope.get("stream_type") != expected_type:
        raise GateFailure(f"stream type changed for {stat.label}")
    if envelope.get("adapter_id") != "ccxt_crypto":
        raise GateFailure(f"adapter identity changed for {stat.label}")
    if envelope.get("executionTargetId") != "okx-spot-demo-paper-1":
        raise GateFailure(f"execution target changed for {stat.label}")
    if envelope.get("marketDataTargetId") != "okx-spot-demo-market-1":
        raise GateFailure(f"market-data target changed for {stat.label}")
    sequence = int(envelope.get("sequence") or 0)
    if sequence <= stat.last_sequence:
        raise GateFailure(f"non-monotonic sequence for {stat.label}")
    payload = envelope.get("payload")
    if not isinstance(payload, dict):
        raise GateFailure(f"payload is missing for {stat.label}")
    payload_time = _payload_time(stat.kind, payload)
    payload_age = 0.0
    if payload_time is not None:
        payload_age = max(0.0, (received_at - payload_time).total_seconds())
        if payload_age > _MAX_PAYLOAD_AGE_SECONDS[stat.kind]:
            raise GateFailure(f"stale {stat.kind} payload for {stat.label}")
    if stat.last_received_monotonic is not None:
        stat.max_gap_seconds = max(
            stat.max_gap_seconds,
            received_monotonic - stat.last_received_monotonic,
        )
    stat.count += 1
    stat.first_at_utc = stat.first_at_utc or received_at.isoformat().replace("+00:00", "Z")
    stat.last_at_utc = received_at.isoformat().replace("+00:00", "Z")
    stat.last_received_monotonic = received_monotonic
    stat.last_sequence = sequence
    stat.max_payload_age_seconds = max(stat.max_payload_age_seconds, payload_age)


def _enforce_continuous_liveness(
    stat: StreamStats,
    *,
    received_monotonic: float,
    started_monotonic: float,
) -> None:
    # A trade channel emits business events, not heartbeats. A quiet Demo
    # market is therefore not evidence that the shared OKX public WebSocket is
    # disconnected. Ticker proves continuous liveness on that same transport;
    # trade events still enforce identity, sequence and payload freshness, and
    # the completed window still requires multiple genuine events.
    if stat.kind not in _CONTINUOUS_LIVENESS_KINDS:
        return
    baseline = stat.last_received_monotonic or started_monotonic
    if received_monotonic - baseline > _MAX_GAP_SECONDS[stat.kind]:
        raise GateFailure(f"maximum continuous gap exceeded for {stat.label}")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--stream", action="append", type=_parse_stream, required=True)
    parser.add_argument("--evidence-root", default="logs/phase4")
    parser.add_argument("--env-file", default="config/broker_runner_service.env")
    parser.add_argument("--duration-seconds", type=int, default=4 * 60 * 60)
    parser.add_argument("--progress-seconds", type=int, default=60)
    args = parser.parse_args()
    if args.duration_seconds <= 0 or args.progress_seconds <= 0:
        parser.error("duration and progress interval must be positive")
    streams = dict(args.stream)
    expected = {
        f"{symbol}:{kind}"
        for symbol in ("BTC/USDT", "ETH/USDT")
        for kind in _STREAM_TYPES
    }
    if set(streams) != expected or len(set(streams.values())) != len(expected):
        parser.error("exactly one unique ticker/trade/bar channel is required for BTC and ETH")
    args.streams = streams
    return args


def _redis_url(env_file: str) -> str:
    configured = os.environ.get("REDIS_URL", "").strip()
    if configured:
        return configured
    path = Path(env_file).resolve()
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise GateFailure("Broker Runner env file must not be group/world accessible")
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("REDIS_URL="):
            configured = line.partition("=")[2].strip()
            break
    parsed = urlparse(configured)
    if parsed.scheme not in {"redis", "rediss"} or not parsed.hostname:
        raise GateFailure("REDIS_URL is missing or invalid")
    return configured


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    redis_url = _redis_url(args.env_file)
    started_at_utc = _iso_now()
    writer = EvidenceWriter(Path(args.evidence_root), args.run_id)
    stats_by_channel = {
        channel: StreamStats(label=label, channel=channel)
        for label, channel in args.streams.items()
    }
    client = redis.from_url(redis_url, decode_responses=True)
    pubsub = client.pubsub()
    started = time.monotonic()
    deadline = started + args.duration_seconds
    next_progress = started
    writer.event(
        "public_stream_gate_started",
        {
            "durationSeconds": args.duration_seconds,
            "streams": {stat.label: stat.channel for stat in stats_by_channel.values()},
        },
    )
    try:
        await pubsub.subscribe(*stats_by_channel)
        while True:
            now_monotonic = time.monotonic()
            if now_monotonic >= deadline:
                break
            message = await pubsub.get_message(
                ignore_subscribe_messages=True,
                timeout=min(5.0, max(0.1, deadline - now_monotonic)),
            )
            received_monotonic = time.monotonic()
            received_at = datetime.now(UTC)
            if message and message.get("type") == "message":
                channel = str(message.get("channel") or "")
                stat = stats_by_channel.get(channel)
                if stat is None:
                    raise GateFailure("received an unexpected stream channel")
                _record_message(
                    stat,
                    _decode_message(message.get("data")),
                    received_monotonic=received_monotonic,
                    received_at=received_at,
                )

            for stat in stats_by_channel.values():
                _enforce_continuous_liveness(
                    stat,
                    received_monotonic=received_monotonic,
                    started_monotonic=started,
                )

            if received_monotonic >= next_progress:
                writer.event(
                    "public_stream_gate_progress",
                    {
                        "streams": {
                            stat.label: stat.safe_summary()
                            for stat in stats_by_channel.values()
                        }
                    },
                )
                next_progress = received_monotonic + args.progress_seconds

        for stat in stats_by_channel.values():
            if stat.count < 2:
                raise GateFailure(f"insufficient events for {stat.label}")
        summary = {
            "decision": "PASS",
            "startedAtUtc": started_at_utc,
            "completedAtUtc": _iso_now(),
            "durationSeconds": round(time.monotonic() - started, 3),
            "streams": {
                stat.label: stat.safe_summary() for stat in stats_by_channel.values()
            },
        }
        writer.event("public_stream_gate_completed", summary)
        writer.summary(summary)
        return summary
    except BaseException as exc:
        summary = {
            "decision": "FAIL",
            "completedAtUtc": _iso_now(),
            "failureType": type(exc).__name__,
            "failure": str(exc),
            "durationSeconds": round(time.monotonic() - started, 3),
            "streams": {
                stat.label: stat.safe_summary() for stat in stats_by_channel.values()
            },
        }
        writer.event("public_stream_gate_failed", summary)
        writer.summary(summary)
        raise
    finally:
        await pubsub.aclose()
        await client.aclose()


def main() -> int:
    args = _parse_args()
    try:
        summary = asyncio.run(_run(args))
    except BaseException as exc:
        print(f"Phase 4 public stream gate failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
