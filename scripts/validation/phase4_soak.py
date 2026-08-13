#!/usr/bin/env python3
"""Record fail-closed Phase 4 OKX Demo 48-hour soak evidence."""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse

try:
    from scripts.validation.phase4_read_only_gate import (
        EvidenceWriter,
        GateFailure,
        LoopbackClient,
        _hash,
        _parse_time,
        _utc_now,
    )
except ModuleNotFoundError:  # Direct execution adds scripts/validation to sys.path.
    from phase4_read_only_gate import (  # type: ignore[no-redef]
        EvidenceWriter,
        GateFailure,
        LoopbackClient,
        _hash,
        _parse_time,
        _utc_now,
    )


_TARGET = "okx-spot-demo-paper-1"
_INSTRUMENTS = {
    "crypto-spot:BTC-USDT:OKX",
    "crypto-spot:ETH-USDT:OKX",
}
_SYMBOLS = ("BTC/USDT", "ETH/USDT")
_CURRENCIES = {"BTC", "ETH", "USDT"}


@dataclass
class SoakStats:
    started_at_utc: str
    samples: int = 0
    transient_failures: int = 0
    consecutive_failures: int = 0
    max_consecutive_failures: int = 0
    generations: set[int] = field(default_factory=set)
    metadata_hashes: dict[str, str] = field(default_factory=dict)
    baseline_hashes: dict[str, str] = field(default_factory=dict)
    max_ticker_age_seconds: float = 0.0
    max_bar_age_seconds: float = 0.0

    def safe_summary(self) -> dict[str, Any]:
        return {
            "startedAtUtc": self.started_at_utc,
            "samples": self.samples,
            "transientFailures": self.transient_failures,
            "maxConsecutiveFailures": self.max_consecutive_failures,
            "generations": sorted(self.generations),
            "metadataHashes": self.metadata_hashes,
            "baselineHashes": self.baseline_hashes,
            "maxTickerAgeSeconds": round(self.max_ticker_age_seconds, 3),
            "maxBarAgeSeconds": round(self.max_bar_age_seconds, 3),
        }


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise GateFailure(message)


def _unknown_status(value: Any) -> bool:
    if isinstance(value, Mapping):
        return any(
            (str(item).upper() == "UNKNOWN" if str(key).lower() == "status" else _unknown_status(item))
            for key, item in value.items()
        )
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return any(_unknown_status(item) for item in value)
    return False


def _target_scoped(
    rows: Any, *, name: str, identity_field: str | None = None
) -> list[Mapping[str, Any]]:
    _require(isinstance(rows, list), f"{name} payload is not a list")
    normalized = [row for row in rows if isinstance(row, Mapping)]
    _require(len(normalized) == len(rows), f"{name} contains a non-object row")
    def target(row: Mapping[str, Any]) -> Any:
        if identity_field is None:
            return row.get("executionTargetId")
        identity = row.get(identity_field)
        return identity.get("executionTargetId") if isinstance(identity, Mapping) else None

    _require(all(target(row) == _TARGET for row in normalized), f"{name} execution target changed")
    return normalized


def _stable_reconciliation_projection(payload: Mapping[str, Any]) -> dict[str, Any]:
    order_updates = _target_scoped(
        payload.get("orderUpdates") or [], name="order updates", identity_field="identity"
    )
    fills = _target_scoped(
        payload.get("fills") or [], name="fills", identity_field="orderIdentity"
    )
    positions = _target_scoped(payload.get("positions") or [], name="positions")
    balances = _target_scoped(payload.get("balances") or [], name="balances")
    _require(
        all(row.get("instrumentId") in _INSTRUMENTS for row in positions),
        "position instrument escaped the reviewed soak universe",
    )
    _require(
        all(str(row.get("currency") or "").upper() in _CURRENCIES for row in balances),
        "balance currency escaped the reviewed soak universe",
    )
    _require(not _unknown_status((order_updates, fills)), "UNKNOWN order or fill appeared")
    return {
        "orderUpdates": sorted(
            (
                row.get("identity", {}).get("executionTargetId"),
                row.get("identity", {}).get("brokerOrderId"),
                row.get("commandId"),
                row.get("clientOrderId"),
                row.get("instrumentId"),
                row.get("status"),
                row.get("cumulativeFilledDecimal"),
                row.get("remainingDecimal"),
                row.get("averageFillPriceDecimal"),
                row.get("eventTime"),
            )
            for row in order_updates
        ),
        "fills": sorted(
            (
                row.get("fillId"),
                row.get("brokerExecutionId"),
                row.get("orderIdentity", {}).get("executionTargetId"),
                row.get("orderIdentity", {}).get("brokerOrderId"),
                row.get("instrumentId"),
                row.get("positionGroupId"),
                row.get("side"),
                row.get("quantityDecimal"),
                row.get("priceDecimal"),
                row.get("feeDecimal"),
                row.get("feeCurrency"),
                row.get("liquidityRole"),
                row.get("eventTime"),
            )
            for row in fills
        ),
        "positions": sorted(
            (
                row.get("accountId"),
                row.get("instrumentId"),
                row.get("positionGroupId"),
                row.get("quantityDecimal"),
                row.get("averagePriceDecimal"),
                row.get("settlementCurrency"),
            )
            for row in positions
        ),
        "balances": sorted(
            (
                row.get("accountId"),
                row.get("currency"),
                row.get("balanceType"),
                row.get("amountDecimal"),
            )
            for row in balances
        ),
    }


def _sample(client: LoopbackClient, stats: SoakStats) -> dict[str, Any]:
    now = _utc_now()
    health = client.request("/healthz")
    manifest = client.request("/broker/manifest")
    connection = client.request("/broker/connection")
    metadata = client.request("/broker/v2/market-metadata")
    open_orders = client.request("/broker/orders/open")
    completed_orders = client.request("/broker/orders/completed")
    executions = client.request("/broker/orders/executions")
    reconciliation = client.request("/broker/v2/reconciliation")

    _require(health.get("status") == "ok", "Broker Runner health is not ok")
    _require(manifest.get("adapter_id") == "ccxt_crypto", "ccxt_crypto is not active")
    _require(manifest.get("environment") == "PAPER", "adapter is not PAPER")
    native = manifest.get("capabilities", {}).get("native", {})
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
    _require(native.get("executionTargetId") == _TARGET, "manifest target changed")
    _require(set(native.get("allowedSymbols") or []) == set(_SYMBOLS), "symbol allowlist changed")

    diagnostics = connection.get("diagnostics", {})
    _require(connection.get("connected") is True, "adapter is disconnected")
    _require(connection.get("state") == "trading_ready", "adapter is not trading-ready")
    _require(diagnostics.get("sandbox") is True, "sandbox is not enabled")
    _require(diagnostics.get("live") is False, "live capability is enabled")
    _require(diagnostics.get("simulatedTradingHeader") is True, "Demo header is not verified")
    generation = int(diagnostics.get("generation") or 0)
    _require(generation > 0, "connection generation is missing")
    stats.generations.add(generation)

    _require(isinstance(metadata, list), "market metadata payload is invalid")
    current_metadata_hashes = {
        str(row["instrumentId"]): str(row["metadataHash"])
        for row in metadata
        if isinstance(row, Mapping)
    }
    _require(set(current_metadata_hashes) == _INSTRUMENTS, "market metadata set changed")
    if stats.metadata_hashes:
        _require(current_metadata_hashes == stats.metadata_hashes, "market metadata hash changed")
    else:
        stats.metadata_hashes = current_metadata_hashes

    _require(isinstance(open_orders, list), "open orders payload is invalid")
    _require(not open_orders, "working order appeared during soak")
    _require(isinstance(completed_orders, list), "completed orders payload is invalid")
    _require(isinstance(executions, list), "executions payload is invalid")
    _require(not _unknown_status((completed_orders, executions)), "UNKNOWN order appeared")
    _require(reconciliation.get("executionTargetId") == _TARGET, "reconciliation target changed")
    projection = _stable_reconciliation_projection(reconciliation)
    current_baseline_hashes = {
        "completedOrders": _hash(completed_orders),
        "executions": _hash(executions),
        "orderUpdates": _hash(projection["orderUpdates"]),
        "fills": _hash(projection["fills"]),
        "positions": _hash(projection["positions"]),
        "balances": _hash(projection["balances"]),
    }
    if stats.baseline_hashes:
        _require(current_baseline_hashes == stats.baseline_hashes, "soak account baseline drifted")
    else:
        stats.baseline_hashes = current_baseline_hashes

    ticker_ages: dict[str, float] = {}
    bar_ages: dict[str, float] = {}
    for symbol in _SYMBOLS:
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

    return {
        "state": connection.get("state"),
        "generation": generation,
        "deploymentContract": "real-okx-demo-without-phase-feature-flags",
        "metadataHashes": current_metadata_hashes,
        "tickerAgeSeconds": {key: round(value, 3) for key, value in ticker_ages.items()},
        "barAgeSeconds": {key: round(value, 3) for key, value in bar_ages.items()},
        "counts": {
            "openOrders": len(open_orders),
            "completedOrders": len(completed_orders),
            "executions": len(executions),
            "orderUpdates": len(projection["orderUpdates"]),
            "fills": len(projection["fills"]),
            "positions": len(projection["positions"]),
            "balances": len(projection["balances"]),
        },
        "baselineHashes": current_baseline_hashes,
    }


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:8115")
    parser.add_argument("--evidence-root", default="logs/phase4")
    parser.add_argument("--duration-seconds", type=int, default=48 * 60 * 60)
    parser.add_argument("--interval-seconds", type=int, default=60)
    parser.add_argument("--request-timeout-seconds", type=float, default=30)
    parser.add_argument("--max-outage-seconds", type=int, default=120)
    args = parser.parse_args(argv)
    parsed = urlparse(args.base_url)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        parser.error("Phase 4 soak recorder only permits loopback HTTP")
    if args.duration_seconds <= 0 or args.interval_seconds <= 0:
        parser.error("duration and interval must be positive")
    if args.max_outage_seconds < args.interval_seconds:
        parser.error("max outage must be at least one interval")
    return args


def run(args: argparse.Namespace) -> dict[str, Any]:
    writer = EvidenceWriter(Path(args.evidence_root), args.run_id)
    client = LoopbackClient(args.base_url, args.request_timeout_seconds)
    stats = SoakStats(started_at_utc=_utc_now().isoformat().replace("+00:00", "Z"))
    started_monotonic = time.monotonic()
    deadline = started_monotonic + args.duration_seconds
    writer.event(
        "soak_started",
        {"durationSeconds": args.duration_seconds, "intervalSeconds": args.interval_seconds},
    )
    try:
        while True:
            sample_started = time.monotonic()
            try:
                payload = _sample(client, stats)
                stats.samples += 1
                stats.consecutive_failures = 0
                writer.event("soak_sample", payload)
            except (GateFailure, OSError, ValueError, urllib.error.URLError) as exc:
                stats.transient_failures += 1
                stats.consecutive_failures += 1
                stats.max_consecutive_failures = max(
                    stats.max_consecutive_failures, stats.consecutive_failures
                )
                writer.event("soak_sample_failed", {"type": type(exc).__name__, "message": str(exc)})
                if stats.consecutive_failures * args.interval_seconds > args.max_outage_seconds:
                    raise GateFailure("maximum continuous soak outage exceeded") from exc
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(remaining, max(0.0, args.interval_seconds - (time.monotonic() - sample_started))))
        _require(stats.samples > 1, "insufficient successful soak samples")
        summary = {
            "decision": "PASS",
            "completedAtUtc": _utc_now().isoformat().replace("+00:00", "Z"),
            "durationSeconds": round(time.monotonic() - started_monotonic, 3),
            **stats.safe_summary(),
        }
        writer.event("soak_completed", summary)
        writer.summary(summary)
        return summary
    except BaseException as exc:
        summary = {
            "decision": "FAIL",
            "completedAtUtc": _utc_now().isoformat().replace("+00:00", "Z"),
            "failureType": type(exc).__name__,
            "failure": str(exc),
            "durationSeconds": round(time.monotonic() - started_monotonic, 3),
            **stats.safe_summary(),
        }
        writer.event("soak_failed", summary)
        writer.summary(summary)
        raise


def main(argv: Sequence[str] | None = None) -> int:
    try:
        summary = run(_parse_args(argv))
    except BaseException as exc:
        print(f"Phase 4 soak failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
