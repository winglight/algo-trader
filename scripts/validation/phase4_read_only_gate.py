#!/usr/bin/env python3
"""Record fail-closed Phase 4 OKX Demo read-only gate evidence."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


class GateFailure(RuntimeError):
    """Raised when a Phase 4 read-only invariant is violated."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso_now() -> str:
    return _utc_now().isoformat().replace("+00:00", "Z")


def _parse_time(value: Any) -> datetime:
    text = str(value or "").strip().replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _hash(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


class EvidenceWriter:
    def __init__(self, root: Path, run_id: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", run_id):
            raise GateFailure("run id contains unsafe characters")
        self.directory = root / run_id
        self.directory.mkdir(parents=True, exist_ok=False)
        os.chmod(self.directory, 0o700)
        self.events_path = self.directory / "evidence.jsonl"
        self.summary_path = self.directory / "summary.json"

    def event(self, name: str, payload: dict[str, Any]) -> None:
        row = {"event": name, "occurredAtUtc": _iso_now(), "payload": payload}
        with self.events_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n")
        os.chmod(self.events_path, 0o600)

    def summary(self, payload: dict[str, Any]) -> None:
        self.summary_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        os.chmod(self.summary_path, 0o600)


class LoopbackClient:
    def __init__(self, base_url: str, timeout: float) -> None:
        parsed = urlparse(base_url)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise GateFailure("Phase 4 gate recorder only permits loopback HTTP")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def request(self, path: str, payload: dict[str, Any] | None = None) -> Any:
        data = None if payload is None else json.dumps(payload).encode()
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers={"Content-Type": "application/json"} if data is not None else {},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read())
        except (OSError, urllib.error.URLError) as exc:
            # Include only the fixed route, never request payloads or query strings.
            # This keeps evidence safe while identifying the read-only operation
            # that exhausted its request budget.
            raise OSError(f"read-only request failed for {path}: {exc}") from exc


@dataclass
class GateStats:
    started_at_utc: str
    samples: int = 0
    transient_failures: int = 0
    consecutive_failures: int = 0
    max_consecutive_failures: int = 0
    metadata_hashes: dict[str, str] = field(default_factory=dict)
    max_ticker_age_seconds: float = 0
    max_bar_age_seconds: float = 0
    generations: set[int] = field(default_factory=set)
    position_identity_hash: str | None = None
    balance_identity_hash: str | None = None

    def safe_summary(self) -> dict[str, Any]:
        return {
            "startedAtUtc": self.started_at_utc,
            "samples": self.samples,
            "transientFailures": self.transient_failures,
            "maxConsecutiveFailures": self.max_consecutive_failures,
            "metadataHashes": self.metadata_hashes,
            "maxTickerAgeSeconds": round(self.max_ticker_age_seconds, 3),
            "maxBarAgeSeconds": round(self.max_bar_age_seconds, 3),
            "generations": sorted(self.generations),
            "positionIdentityHash": self.position_identity_hash,
            "balanceIdentityHash": self.balance_identity_hash,
        }


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise GateFailure(message)


def _sample(client: LoopbackClient, gate: str, stats: GateStats) -> dict[str, Any]:
    now = _utc_now()
    health = client.request("/healthz")
    manifest = client.request("/broker/manifest")
    connection = client.request("/broker/connection")
    metadata = client.request("/broker/v2/market-metadata")
    _require(health.get("status") == "ok", "Broker Runner health is not ok")
    _require(manifest.get("adapter_id") == "ccxt_crypto", "ccxt_crypto is not active")
    _require(manifest.get("environment") == "PAPER", "adapter is not PAPER")
    native = manifest.get("capabilities", {}).get("native", {})
    expected_private = gate == "gate-b"
    removed_flags = {
        "publicDataEnabled",
        "privateReadEnabled",
        "tradingEnabled",
        "marketOrderEnabled",
    }
    _require(
        not (removed_flags & set(native)),
        "removed Phase 4 feature flags reappeared in the manifest",
    )
    _require(native.get("paperOnly") is True, "adapter is not paper-only")
    _require(native.get("exchangeId") == "okx", "exchange identity changed")
    _require(
        native.get("executionTargetId") == "okx-spot-demo-paper-1",
        "manifest target changed",
    )
    diagnostics = connection.get("diagnostics", {})
    _require(connection.get("connected") is True, "adapter is disconnected")
    _require(diagnostics.get("sandbox") is True, "sandbox is not enabled")
    _require(diagnostics.get("live") is False, "live capability is enabled")
    _require(connection.get("state") == "trading_ready", "connection is not deployment-ready")
    generation = int(diagnostics.get("generation") or 0)
    _require(generation > 0, "connection generation is missing")
    stats.generations.add(generation)

    current_hashes = {str(row["instrumentId"]): str(row["metadataHash"]) for row in metadata}
    _require(
        set(current_hashes) == {"crypto-spot:BTC-USDT:OKX", "crypto-spot:ETH-USDT:OKX"},
        "market metadata instrument set changed",
    )
    if stats.metadata_hashes:
        _require(current_hashes == stats.metadata_hashes, "market metadata hash changed")
    else:
        stats.metadata_hashes = current_hashes

    ticker_ages: dict[str, float] = {}
    bar_ages: dict[str, float] = {}
    for symbol in ("BTC/USDT", "ETH/USDT"):
        snapshot = client.request("/broker/market/snapshot", {"contract": {"symbol": symbol}})
        ticker_age = max(0.0, (now - _parse_time(snapshot.get("timestamp"))).total_seconds())
        _require(ticker_age <= 120, f"stale ticker for {symbol}")
        _require(snapshot.get("last") is not None, f"ticker last price missing for {symbol}")
        bars = client.request(
            "/broker/market/historical-bars",
            {"contract": {"symbol": symbol}, "bar_size": "1 min", "duration": "1 D"},
        )
        _require(bool(bars), f"historical bars missing for {symbol}")
        bar_age = max(0.0, (now - _parse_time(bars[-1].get("time"))).total_seconds())
        _require(bar_age <= 180, f"stale bar for {symbol}")
        ticker_ages[symbol] = ticker_age
        bar_ages[symbol] = bar_age
    stats.max_ticker_age_seconds = max(stats.max_ticker_age_seconds, *ticker_ages.values())
    stats.max_bar_age_seconds = max(stats.max_bar_age_seconds, *bar_ages.values())

    private_counts: dict[str, int] | None = None
    if expected_private:
        open_orders = client.request("/broker/orders/open")
        executions = client.request("/broker/orders/executions")
        reconciliation = client.request("/broker/v2/reconciliation")
        _require(reconciliation.get("executionTargetId") == "okx-spot-demo-paper-1", "target changed")
        _require(not open_orders, "working order appeared during read-only gate")
        _require(not executions, "execution appeared during read-only gate")
        _require(not reconciliation.get("orderUpdates"), "order update appeared during read-only gate")
        _require(not reconciliation.get("fills"), "fill appeared during read-only gate")
        positions = reconciliation.get("positions") or []
        balances = reconciliation.get("balances") or []
        position_identity = sorted(
            (row.get("instrumentId"), row.get("positionGroupId")) for row in positions
        )
        balance_identity = sorted(
            (row.get("currency"), row.get("balanceType")) for row in balances
        )
        current_position_hash = _hash(position_identity)
        current_balance_hash = _hash(balance_identity)
        if stats.position_identity_hash is not None:
            _require(current_position_hash == stats.position_identity_hash, "position identity drifted")
            _require(current_balance_hash == stats.balance_identity_hash, "balance identity drifted")
        stats.position_identity_hash = current_position_hash
        stats.balance_identity_hash = current_balance_hash
        private_counts = {
            "openOrders": len(open_orders),
            "executions": len(executions),
            "orderUpdates": len(reconciliation.get("orderUpdates") or []),
            "fills": len(reconciliation.get("fills") or []),
            "positions": len(positions),
            "balances": len(balances),
        }

    return {
        "gate": gate,
        "state": connection.get("state"),
        "generation": generation,
        "deploymentContract": "real-okx-demo-without-phase-feature-flags",
        "metadataHashes": current_hashes,
        "tickerAgeSeconds": {key: round(value, 3) for key, value in ticker_ages.items()},
        "barAgeSeconds": {key: round(value, 3) for key, value in bar_ages.items()},
        "privateCounts": private_counts,
    }


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--gate", choices=("gate-a", "gate-b"), required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:8115")
    parser.add_argument("--evidence-root", default="logs/phase4")
    parser.add_argument("--duration-seconds", type=int, default=4 * 60 * 60)
    parser.add_argument("--interval-seconds", type=int, default=60)
    parser.add_argument("--request-timeout-seconds", type=float, default=30)
    parser.add_argument("--max-outage-seconds", type=int, default=120)
    args = parser.parse_args()
    if args.duration_seconds <= 0 or args.interval_seconds <= 0:
        parser.error("duration and interval must be positive")
    if args.max_outage_seconds < args.interval_seconds:
        parser.error("max outage must be at least one interval")
    return args


def main() -> int:
    args = _parse_args()
    writer = EvidenceWriter(Path(args.evidence_root), args.run_id)
    client = LoopbackClient(args.base_url, args.request_timeout_seconds)
    stats = GateStats(started_at_utc=_iso_now())
    deadline = time.monotonic() + args.duration_seconds
    writer.event(
        "gate_started",
        {"gate": args.gate, "durationSeconds": args.duration_seconds, "intervalSeconds": args.interval_seconds},
    )
    try:
        while True:
            sample_started = time.monotonic()
            try:
                payload = _sample(client, args.gate, stats)
                stats.samples += 1
                stats.consecutive_failures = 0
                writer.event("gate_sample", payload)
            except (GateFailure, OSError, ValueError, urllib.error.URLError) as exc:
                stats.transient_failures += 1
                stats.consecutive_failures += 1
                stats.max_consecutive_failures = max(
                    stats.max_consecutive_failures, stats.consecutive_failures
                )
                writer.event("gate_sample_failed", {"type": type(exc).__name__, "message": str(exc)})
                if stats.consecutive_failures * args.interval_seconds > args.max_outage_seconds:
                    raise GateFailure("maximum continuous outage exceeded") from exc
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(remaining, max(0.0, args.interval_seconds - (time.monotonic() - sample_started))))
        _require(stats.samples > 1, "insufficient successful samples")
        summary = {
            "gate": args.gate,
            "decision": "PASS",
            "completedAtUtc": _iso_now(),
            **stats.safe_summary(),
        }
        writer.event("gate_completed", summary)
        writer.summary(summary)
        print(json.dumps(summary, sort_keys=True))
        return 0
    except BaseException as exc:
        summary = {
            "gate": args.gate,
            "decision": "FAIL",
            "completedAtUtc": _iso_now(),
            "failureType": type(exc).__name__,
            "failure": str(exc),
            **stats.safe_summary(),
        }
        writer.event("gate_failed", summary)
        writer.summary(summary)
        print(json.dumps(summary, sort_keys=True), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
