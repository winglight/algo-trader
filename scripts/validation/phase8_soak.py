#!/usr/bin/env python3
"""Continuous, fail-closed Phase 8 Alpaca Paper trading-day soak recorder."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import signal
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import quote, urlparse

import websockets
from websockets.exceptions import ConnectionClosed

from scripts.validation.phase8_broker_e2e import (
    ApiClient,
    EvidenceRecorder,
    Phase8Error,
    read_secret_file,
)


TOPICS = ("market.ticker", "market.price.latest", "market.bar")
TIMESTAMP_KEYS = (
    "end_time",
    "endTime",
    "event_time",
    "eventTime",
    "timestamp",
    "updated_at",
    "updatedAt",
    "time",
    "start_time",
    "startTime",
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, (int, float)):
        seconds = float(value)
        if seconds > 10_000_000_000:
            seconds /= 1000.0
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _event_timestamp(payload: Any) -> datetime | None:
    queue = [payload]
    visited = 0
    while queue and visited < 40:
        value = queue.pop(0)
        visited += 1
        if isinstance(value, Mapping):
            for key in TIMESTAMP_KEYS:
                parsed = _parse_timestamp(value.get(key))
                if parsed is not None:
                    return parsed
            for key in ("bar", "trade", "quote", "data", "payload"):
                child = value.get(key)
                if isinstance(child, (Mapping, list, tuple)):
                    queue.append(child)
        elif isinstance(value, (list, tuple)):
            queue.extend(value[:5])
    return None


def _payload_symbol(payload: Any, fallback: str) -> str:
    if isinstance(payload, Mapping):
        for key in ("symbol", "ticker"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip().upper()
        for key in ("bar", "trade", "quote", "data", "payload"):
            child = payload.get(key)
            if isinstance(child, Mapping):
                nested = _payload_symbol(child, "")
                if nested:
                    return nested
    return fallback.upper()


def _contains_any_key(payload: Any, keys: set[str]) -> bool:
    if not isinstance(payload, Mapping):
        return False
    if keys.intersection(str(key) for key in payload):
        return True
    return any(
        _contains_any_key(payload.get(key), keys)
        for key in ("data", "payload", "ticker", "trade", "quote")
        if isinstance(payload.get(key), Mapping)
    )


def _stream_name(event: str) -> str | None:
    normalized = event.strip().lower()
    for topic in TOPICS:
        if normalized == topic or normalized.startswith(f"{topic}.") or normalized.startswith(
            f"{topic}:"
        ):
            return topic
    return None


@dataclass(slots=True)
class SoakStats:
    counts: Counter[str] = field(default_factory=Counter)
    last_timestamp: dict[str, datetime] = field(default_factory=dict)
    max_lag_seconds: dict[str, float] = field(default_factory=dict)
    seen_payloads: set[str] = field(default_factory=set)
    duplicate_events: int = 0
    timestamp_regressions: int = 0
    timestamp_missing: int = 0
    warning_count: int = 0
    disconnect_count: int = 0
    reconnect_count: int = 0
    health_failure_count: int = 0
    trade_samples: Counter[str] = field(default_factory=Counter)
    quote_samples: Counter[str] = field(default_factory=Counter)
    fatal_reasons: list[str] = field(default_factory=list)

    def observe_event(
        self,
        *,
        subscribed_symbol: str,
        event: str,
        payload: Any,
        received_at: datetime,
    ) -> list[dict[str, Any]]:
        stream = _stream_name(event)
        if stream is None:
            return []
        symbol = _payload_symbol(payload, subscribed_symbol)
        key = f"{symbol}|{stream}"
        self.counts[key] += 1
        if stream == "market.ticker":
            if _contains_any_key(payload, {"trade", "last", "last_price", "price", "trade_price"}):
                self.trade_samples[symbol] += 1
            if _contains_any_key(payload, {"quote", "bid", "ask", "bid_price", "ask_price"}):
                self.quote_samples[symbol] += 1

        alerts: list[dict[str, Any]] = []
        event_at = _event_timestamp(payload)
        if event_at is None:
            self.timestamp_missing += 1
        else:
            previous = self.last_timestamp.get(key)
            if previous is not None and event_at < previous:
                self.timestamp_regressions += 1
                reason = f"timestamp_regression:{key}"
                self.fatal_reasons.append(reason)
                alerts.append(
                    {
                        "severity": "fatal",
                        "reason": reason,
                        "previous": previous.isoformat(),
                        "current": event_at.isoformat(),
                    }
                )
            if previous is None or event_at > previous:
                self.last_timestamp[key] = event_at
            lag = max(0.0, (received_at - event_at).total_seconds())
            self.max_lag_seconds[key] = max(self.max_lag_seconds.get(key, 0.0), lag)
            if lag > 60.0:
                reason = f"market_data_lag_stop:{key}"
                self.fatal_reasons.append(reason)
                alerts.append({"severity": "fatal", "reason": reason, "lag_seconds": lag})
            elif lag > 10.0:
                self.warning_count += 1
                alerts.append(
                    {
                        "severity": "warning",
                        "reason": f"market_data_lag_warning:{key}",
                        "lag_seconds": lag,
                    }
                )

        digest_input = json.dumps(
            {"event": event, "symbol": symbol, "payload": payload},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        digest = hashlib.sha256(digest_input).hexdigest()
        if digest in self.seen_payloads:
            self.duplicate_events += 1
            alerts.append(
                {
                    "severity": "notice",
                    "reason": f"duplicate_event:{key}",
                    "payload_fingerprint": digest[:16],
                }
            )
        else:
            self.seen_payloads.add(digest)
        return alerts

    def summary(self) -> dict[str, Any]:
        return {
            "counts": dict(sorted(self.counts.items())),
            "trade_samples": dict(sorted(self.trade_samples.items())),
            "quote_samples": dict(sorted(self.quote_samples.items())),
            "max_lag_seconds": {
                key: round(value, 6) for key, value in sorted(self.max_lag_seconds.items())
            },
            "duplicate_events": self.duplicate_events,
            "timestamp_regressions": self.timestamp_regressions,
            "timestamp_missing": self.timestamp_missing,
            "warning_count": self.warning_count,
            "disconnect_count": self.disconnect_count,
            "reconnect_count": self.reconnect_count,
            "health_failure_count": self.health_failure_count,
            "fatal_reasons": list(dict.fromkeys(self.fatal_reasons)),
        }


class TokenManager:
    def __init__(self, client: ApiClient, *, refresh_seconds: float = 900.0) -> None:
        self.client = client
        self.refresh_seconds = refresh_seconds
        self._last_login = 0.0
        self._lock = asyncio.Lock()

    async def token(self, *, force: bool = False) -> str:
        async with self._lock:
            if force or not self.client.token or time.monotonic() - self._last_login > self.refresh_seconds:
                await asyncio.to_thread(self.client.login)
                self._last_login = time.monotonic()
            if not self.client.token:
                raise Phase8Error("login response did not contain an access token")
            return self.client.token


class SoakRunner:
    def __init__(self, args: argparse.Namespace) -> None:
        password = read_secret_file(args.admin_password_file)
        self.client = ApiClient(args.base_url, args.username, password, timeout=args.http_timeout)
        self.tokens = TokenManager(self.client)
        self.recorder = EvidenceRecorder(Path(args.evidence_root), args.run_id)
        self.stats = SoakStats()
        self.args = args
        self.stop_event = asyncio.Event()
        self.started_at = _utc_now()
        parsed = urlparse(args.base_url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        self.ws_origin = f"{scheme}://{parsed.netloc}"

    def emit(self, event: str, payload: Mapping[str, Any]) -> None:
        self.recorder.emit(event, payload)

    async def run(self) -> int:
        await self.tokens.token(force=True)
        baseline = await asyncio.to_thread(self.client.request, "GET", "/runtime/broker-adapters")
        if not isinstance(baseline, Mapping):
            raise Phase8Error("broker runtime response is invalid")
        if str(baseline.get("active_profile_id") or "") != "alpaca_paper":
            raise Phase8Error("Alpaca Paper must be active for soak")
        if bool(baseline.get("gate_active")):
            raise Phase8Error("broker switch gate must be clear for soak")
        self.emit(
            "soak_started",
            {
                "symbols": list(self.args.symbols),
                "topics": list(TOPICS),
                "timeframe": self.args.timeframe,
                "duration_seconds": self.args.duration_seconds,
                "active_profile_id": baseline.get("active_profile_id"),
            },
        )

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.stop_event.set)
            except NotImplementedError:
                pass

        tasks = [
            asyncio.create_task(self._symbol_loop(symbol), name=f"phase8-soak:{symbol}")
            for symbol in self.args.symbols
        ]
        tasks.append(asyncio.create_task(self._health_loop(), name="phase8-soak:health"))
        tasks.append(asyncio.create_task(self._summary_loop(), name="phase8-soak:summary"))
        try:
            await asyncio.wait_for(self.stop_event.wait(), timeout=self.args.duration_seconds)
        except asyncio.TimeoutError:
            pass
        finally:
            self.stop_event.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        missing = []
        if self.args.require_events:
            for symbol in self.args.symbols:
                for topic in TOPICS:
                    if self.stats.counts[f"{symbol}|{topic}"] <= 0:
                        missing.append(f"{symbol}|{topic}")
                if self.stats.trade_samples[symbol] <= 0:
                    missing.append(f"{symbol}|trade")
                if self.stats.quote_samples[symbol] <= 0:
                    missing.append(f"{symbol}|quote")
        if missing:
            self.stats.fatal_reasons.append("missing_required_events:" + ",".join(missing))
        summary = {
            "started_at": self.started_at.isoformat(),
            "ended_at": _utc_now().isoformat(),
            "elapsed_seconds": round((_utc_now() - self.started_at).total_seconds(), 3),
            **self.stats.summary(),
        }
        self.emit("soak_completed", summary)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 2 if self.stats.fatal_reasons else 0

    async def _symbol_loop(self, symbol: str) -> None:
        disconnected_at: float | None = None
        delay = 5.0
        connected_once = False
        while not self.stop_event.is_set():
            try:
                token = await self.tokens.token(force=disconnected_at is not None)
                client_id = f"phase8-soak-{self.args.run_id}-{symbol.lower()}"
                ws_url = f"{self.ws_origin}/ws/events?client_id={quote(client_id)}&token={quote(token)}"
                async with websockets.connect(
                    ws_url,
                    open_timeout=20,
                    close_timeout=10,
                    max_queue=2048,
                    ping_interval=None,
                ) as socket:
                    if connected_once:
                        self.stats.reconnect_count += 1
                    connected_once = True
                    if disconnected_at is not None:
                        outage = time.monotonic() - disconnected_at
                        self.emit("soak_ws_reconnected", {"symbol": symbol, "outage_seconds": outage})
                        if outage > 300:
                            self.stats.fatal_reasons.append(f"websocket_recovery_timeout:{symbol}")
                            self.stop_event.set()
                    disconnected_at = None
                    delay = 5.0
                    await socket.send(
                        json.dumps(
                            {
                                "action": "subscribe",
                                "topics": list(TOPICS),
                                "symbol": symbol,
                                "timeframe": self.args.timeframe,
                            }
                        )
                    )
                    self.emit("soak_ws_connected", {"symbol": symbol})
                    last_ping = time.monotonic()
                    while not self.stop_event.is_set():
                        if time.monotonic() - last_ping >= 30:
                            await socket.send(json.dumps({"action": "ping"}))
                            last_ping = time.monotonic()
                        try:
                            raw = await asyncio.wait_for(socket.recv(), timeout=5.0)
                        except asyncio.TimeoutError:
                            continue
                        message = json.loads(raw)
                        if not isinstance(message, Mapping):
                            continue
                        if message.get("type") == "error":
                            reason = f"websocket_protocol_error:{symbol}"
                            self.stats.fatal_reasons.append(reason)
                            self.emit(reason, {"symbol": symbol, "message": str(message.get("message") or "")})
                            self.stop_event.set()
                            return
                        if message.get("type") != "event":
                            continue
                        event = str(message.get("event") or message.get("topic") or "")
                        payload = message.get("payload", message.get("data"))
                        alerts = self.stats.observe_event(
                            subscribed_symbol=symbol,
                            event=event,
                            payload=payload,
                            received_at=_utc_now(),
                        )
                        for alert in alerts:
                            self.emit("soak_market_alert", {"symbol": symbol, **alert})
                            if alert.get("severity") == "fatal":
                                self.stop_event.set()
                                return
            except asyncio.CancelledError:
                raise
            except (ConnectionClosed, OSError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
                self.stats.disconnect_count += 1
                if disconnected_at is None:
                    disconnected_at = time.monotonic()
                self.emit(
                    "soak_ws_disconnected",
                    {"symbol": symbol, "error_type": type(exc).__name__, "retry_seconds": delay},
                )
                if time.monotonic() - disconnected_at > 300:
                    self.stats.fatal_reasons.append(f"websocket_recovery_timeout:{symbol}")
                    self.stop_event.set()
                    return
                try:
                    await asyncio.wait_for(self.stop_event.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
                delay = min(60.0, delay * 2)

    async def _health_loop(self) -> None:
        failure_started: float | None = None
        while not self.stop_event.is_set():
            try:
                await self.tokens.token()
                payload = await asyncio.to_thread(
                    self.client.request, "GET", "/runtime/broker-adapters"
                )
                healthy = (
                    isinstance(payload, Mapping)
                    and str(payload.get("active_profile_id") or "") == "alpaca_paper"
                    and not bool(payload.get("gate_active"))
                )
                if not healthy:
                    raise Phase8Error("broker runtime identity or gate is unhealthy")
                if failure_started is not None:
                    self.emit(
                        "soak_health_recovered",
                        {"outage_seconds": time.monotonic() - failure_started},
                    )
                failure_started = None
            except Exception as exc:
                self.stats.health_failure_count += 1
                if failure_started is None:
                    failure_started = time.monotonic()
                outage = time.monotonic() - failure_started
                self.emit(
                    "soak_health_failure",
                    {"error_type": type(exc).__name__, "outage_seconds": outage},
                )
                if outage >= 60:
                    self.stats.fatal_reasons.append("runner_not_ready_60_seconds")
                    self.stop_event.set()
                    return
            try:
                await asyncio.wait_for(
                    self.stop_event.wait(), timeout=self.args.health_interval_seconds
                )
            except asyncio.TimeoutError:
                pass

    async def _summary_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self.stop_event.wait(), timeout=self.args.summary_interval_seconds
                )
            except asyncio.TimeoutError:
                self.emit("soak_progress", self.stats.summary())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:5173")
    parser.add_argument("--username", default="ati-guest")
    parser.add_argument("--admin-password-file", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--evidence-root", default="logs/phase8")
    parser.add_argument("--duration-seconds", type=float, required=True)
    parser.add_argument("--symbols", default="AAPL,SPY")
    parser.add_argument("--timeframe", default="1m")
    parser.add_argument("--health-interval-seconds", type=float, default=15.0)
    parser.add_argument("--summary-interval-seconds", type=float, default=300.0)
    parser.add_argument("--http-timeout", type=float, default=20.0)
    parser.add_argument("--allow-missing-events", action="store_true")
    return parser


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    args = build_parser().parse_args(argv)
    parsed = urlparse(args.base_url)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}:
        raise Phase8Error("Phase 8 soak only permits loopback HTTP endpoints")
    if args.duration_seconds <= 0:
        raise Phase8Error("duration-seconds must be positive")
    if args.health_interval_seconds <= 0 or args.summary_interval_seconds <= 0:
        raise Phase8Error("monitor intervals must be positive")
    symbols = tuple(
        dict.fromkeys(item.strip().upper() for item in args.symbols.split(",") if item.strip())
    )
    if not symbols or any(symbol not in {"AAPL", "SPY"} for symbol in symbols):
        raise Phase8Error("symbols must be AAPL and/or SPY")
    if args.timeframe != "1m":
        raise Phase8Error("Phase 8 soak timeframe must be 1m")
    args.symbols = symbols
    args.require_events = not args.allow_missing_events
    return args


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = _parse_args(argv)
        return asyncio.run(SoakRunner(args).run())
    except Phase8Error as exc:
        print(f"Phase 8 soak failed: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
