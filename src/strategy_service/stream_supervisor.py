"""Strategy market data stream supervisor."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import Any, Iterable, Mapping, Sequence

import httpx

from src.strategy.base import BaseStrategy
from src.strategy.resources import StrategyServiceResources, StrategySubscriptionDemand
from src.strategy.runner import StrategyRunner

LOGGER = logging.getLogger(__name__)
_RECOVERY_SUBSCRIPTION_LOCK_TIMEOUT = 20.0

_DEFAULT_API_BASE_URL = "http://localhost:8000"
_INTERVAL_TOKEN = re.compile(r"^\s*(\d+)\s*([smhdw])\s*$", re.IGNORECASE)


def _parse_timestamp(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except Exception:
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        except Exception:
            return None
    return None


def _label_to_stream(label: str | None) -> str | None:
    if not label:
        return None
    lowered = label.lower()
    if "dom" in lowered or "depth" in lowered:
        return "dom"
    if "candle" in lowered or "bar" in lowered or "kline" in lowered:
        return "bar"
    if "tick" in lowered or "ticker" in lowered:
        return "ticker"
    return None


def _normalise_timeframe_token(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.startswith("bar_"):
        return text[4:]
    return text


def _canonical_stream_name(value: str | None) -> str | None:
    if not value:
        return None
    lowered = str(value).strip().lower()
    if not lowered:
        return None
    if "dom" in lowered or "depth" in lowered:
        return "dom"
    if "bar" in lowered or "candle" in lowered or "kline" in lowered:
        return "bar"
    if "tick" in lowered or "ticker" in lowered:
        return "ticker"
    return lowered


def _interval_seconds(value: str | None) -> int | None:
    token = _normalise_timeframe_token(value)
    if token is None:
        return None
    matched = _INTERVAL_TOKEN.match(token)
    if not matched:
        return None
    amount = int(matched.group(1))
    unit = matched.group(2).lower()
    factor = {
        "s": 1,
        "m": 60,
        "h": 3600,
        "d": 86400,
        "w": 604800,
    }.get(unit)
    if factor is None:
        return None
    return amount * factor


@dataclass(slots=True)
class StreamTelemetry:
    last_data_at: datetime | None
    telemetry_key: str | None


@dataclass(slots=True)
class RecoveryState:
    attempts: int = 0
    last_action: str | None = None
    last_action_at: datetime | None = None
    next_retry_at: float = 0.0
    next_retry_at_time: datetime | None = None
    first_failure_at: datetime | None = None
    last_failure_reason: str | None = None
    restart_requested_at: datetime | None = None
    restart_request_failed_at: datetime | None = None


class StrategyStreamSupervisor:
    """Supervise strategy market data streams and coordinate recovery actions."""

    def __init__(
        self,
        resources: StrategyServiceResources,
        runner: StrategyRunner,
        *,
        interval_seconds: float = 30.0,
        inactivity_threshold_seconds: float = 180.0,
        recovery_max_attempts: int = 3,
        restart_url: str | None = None,
        restart_timeout: float = 5.0,
    ) -> None:
        self._resources = resources
        self._runner = runner
        self._interval = max(5.0, float(interval_seconds))
        self._inactivity_threshold = max(30.0, float(inactivity_threshold_seconds))
        self._recovery_max_attempts = max(1, int(recovery_max_attempts))
        self._restart_url = restart_url
        self._restart_timeout = max(1.0, float(restart_timeout))
        self._states: dict[str, RecoveryState] = {}
        self._last_stream_health: dict[str, tuple[bool, tuple[str, ...]]] = {}
        self._recovery_correlation_ids: dict[str, str] = {}
        self._last_stale_event_ids: dict[str, str] = {}
        self._stop_event = asyncio.Event()

    def stop(self) -> None:
        self._stop_event.set()

    async def run(self) -> None:
        jitter = random.uniform(0.5, 1.5)
        await asyncio.sleep(min(self._interval, 5.0) * jitter)
        while not self._stop_event.is_set():
            try:
                await self._check_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Strategy stream supervisor encountered an error")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._interval)
            except asyncio.TimeoutError:
                continue

    async def _check_once(self) -> None:
        coordinator = self._resources.subscription_coordinator
        telemetry = self._resources.runtime_telemetry
        if coordinator is None or telemetry is None:
            return

        telemetry_snapshot = telemetry.snapshot_all()
        coordinator_snapshot: Mapping[str, Any] | None = None
        try:
            coordinator_snapshot = await coordinator.snapshot_state()
        except Exception:
            LOGGER.debug("Failed to snapshot subscription coordinator", exc_info=True)
        now = datetime.now(timezone.utc)
        for strategy in self._resources.manager.iter_strategies():
            if not getattr(strategy, "active", False):
                continue
            if getattr(strategy, "strategy_type", None) == "screener":
                continue
            demands = self._resources.derive_subscription_targets(strategy)
            expected_streams = self._expected_streams(
                demands,
                snapshot=coordinator_snapshot,
                strategy_name=strategy.name,
            )
            if not expected_streams:
                continue
            stream_data = self._collect_stream_telemetry(
                strategy, demands, telemetry_snapshot
            )
            if not stream_data:
                continue
            inactivity_threshold = self._strategy_inactivity_threshold(
                strategy, demands
            )
            stale_streams = self._find_stale_streams(
                expected_streams,
                stream_data,
                telemetry_snapshot,
                inactivity_threshold=inactivity_threshold,
            )
            if not stale_streams:
                self._emit_subscription_health_event(
                    strategy,
                    stale_streams=set(),
                    expected_streams=expected_streams,
                    inactivity_threshold=inactivity_threshold,
                )
                self._reset_state(strategy.name)
                continue
            self._emit_subscription_health_event(
                strategy,
                stale_streams=stale_streams,
                expected_streams=expected_streams,
                inactivity_threshold=inactivity_threshold,
            )
            await self._recover_strategy(
                strategy,
                stale_streams,
                stream_data,
                now=now,
                inactivity_threshold=inactivity_threshold,
            )

    def _emit_subscription_health_event(
        self,
        strategy: BaseStrategy,
        *,
        stale_streams: set[str],
        expected_streams: set[str],
        inactivity_threshold: float,
    ) -> None:
        reporter = getattr(self._resources, "audit_reporter", None)
        if reporter is None or not getattr(reporter, "enabled", False):
            return
        is_stale = bool(stale_streams)
        stale_tuple = tuple(sorted(stale_streams))
        previous = self._last_stream_health.get(strategy.name)
        current = (is_stale, stale_tuple)
        if previous == current:
            return
        self._last_stream_health[strategy.name] = current
        symbols: list[str] = []
        for raw in (
            getattr(strategy, "symbol", None),
            getattr(strategy, "symbol2", None),
            getattr(strategy, "secondary_symbol", None),
        ):
            if isinstance(raw, str) and raw.strip():
                token = raw.strip().upper()
                if token not in symbols:
                    symbols.append(token)
        correlation_id = self._ensure_recovery_correlation_id(strategy.name)
        event_id = reporter.emit_nowait(
            event_name=(
                "market_data.subscription.stale"
                if is_stale
                else "market_data.subscription.healthy"
            ),
            stage="market_data_pipeline",
            level="warn" if is_stale else "info",
            correlation_id=correlation_id,
            strategy_id=strategy.name,
            symbols=symbols,
            params={
                "stale_streams": list(stale_tuple),
                "expected_streams": sorted(expected_streams),
                "inactivity_threshold_seconds": round(float(inactivity_threshold), 3),
            },
        )
        if is_stale and event_id:
            self._last_stale_event_ids[strategy.name] = event_id
        if not is_stale:
            self._last_stale_event_ids.pop(strategy.name, None)
            self._recovery_correlation_ids.pop(strategy.name, None)

    def _expected_streams(
        self,
        demands: Iterable[StrategySubscriptionDemand],
        *,
        snapshot: Mapping[str, Any] | None = None,
        strategy_name: str | None = None,
    ) -> set[str]:
        streams: set[str] = set()
        if snapshot is not None and strategy_name:
            strategies_snapshot = snapshot.get("strategies")
            if isinstance(strategies_snapshot, Mapping):
                entry = strategies_snapshot.get(strategy_name)
                if isinstance(entry, Mapping):
                    targets = entry.get("targets")
                    if isinstance(targets, Sequence):
                        for target in targets:
                            if not isinstance(target, Mapping):
                                continue
                            target_streams = target.get("streams")
                            if not isinstance(target_streams, Sequence) or isinstance(
                                target_streams, (str, bytes, bytearray)
                            ):
                                target_streams = [target_streams]
                            for stream in target_streams:
                                canonical = _canonical_stream_name(
                                    str(stream) if stream is not None else None
                                )
                                if canonical:
                                    streams.add(canonical)
        for demand in demands:
            streams.update(demand.streams)
        return streams

    def _collect_stream_telemetry(
        self,
        strategy: BaseStrategy,
        demands: Iterable[StrategySubscriptionDemand],
        telemetry_snapshot: Mapping[str, Any],
    ) -> dict[str, StreamTelemetry]:
        demand_items = tuple(demands)
        keys: list[str] = [strategy.name]
        identifier = getattr(strategy, "identifier", None)
        if identifier is not None:
            keys.append(str(identifier))
        symbol = getattr(strategy, "symbol", None)
        interval = getattr(strategy, "interval", None) or getattr(strategy, "timeframe", None)
        if symbol and interval:
            keys.append(f"{strategy.name}:{str(symbol).strip().upper()}:{str(interval).strip()}")
        for demand in demand_items:
            if demand.symbol and demand.timeframe:
                interval_token = _normalise_timeframe_token(demand.timeframe)
                if interval_token:
                    keys.append(f"{strategy.name}:{demand.symbol}:{interval_token}")
        keys = list(dict.fromkeys(keys))

        stream_map: dict[str, StreamTelemetry] = {}
        fallback_key: str | None = None
        for key in keys:
            payload = telemetry_snapshot.get(key)
            if not isinstance(payload, Mapping):
                continue
            summary = payload.get("summary") if isinstance(payload, Mapping) else None
            data_push = payload.get("data_push") if isinstance(payload, Mapping) else None
            label = None
            if isinstance(summary, Mapping):
                label = summary.get("data_label") or summary.get("data_label_display")
            if isinstance(data_push, Mapping) and label is None:
                label = data_push.get("data_label") or data_push.get("data_label_display")
            stream = _label_to_stream(str(label) if label else None)
            last_ts = None
            if isinstance(data_push, Mapping):
                last_ts = _parse_timestamp(data_push.get("last_data_timestamp"))
            if stream:
                stream_map[stream] = StreamTelemetry(last_ts, key)
            elif last_ts is not None:
                fallback_key = key
                stream_map.setdefault("unknown", StreamTelemetry(last_ts, key))

        if "unknown" in stream_map and len(stream_map) == 1:
            stream_map["bar"] = stream_map.pop("unknown")
        if fallback_key and "bar" not in stream_map and "unknown" in stream_map:
            stream_map["bar"] = StreamTelemetry(stream_map["unknown"].last_data_at, fallback_key)

        # Candle strategies can receive frequent in-progress bars while emitting
        # runtime telemetry timestamps only on closed-bar dispatch. Always prefer
        # the most recent strategy-local heartbeat to avoid false stale recovery.
        if "bar" in {stream for demand in demand_items for stream in demand.streams}:
            strategy_last_bar = _parse_timestamp(
                getattr(strategy, "_last_bar_received_at", None)
                or getattr(strategy, "last_bar_received_at", None)
            )
            if strategy_last_bar is not None:
                bar_entry = stream_map.get("bar")
                bar_last = bar_entry.last_data_at if bar_entry is not None else None
                if bar_last is None or strategy_last_bar > bar_last:
                    stream_map["bar"] = StreamTelemetry(
                        strategy_last_bar,
                        bar_entry.telemetry_key if bar_entry is not None else None,
                    )
        return stream_map

    def _find_stale_streams(
        self,
        expected_streams: set[str],
        stream_data: Mapping[str, StreamTelemetry],
        telemetry_snapshot: Mapping[str, Any],
        *,
        inactivity_threshold: float,
    ) -> set[str]:
        now = datetime.now(timezone.utc)
        stale: set[str] = set()
        for stream in expected_streams:
            entry = stream_data.get(stream)
            last_at = entry.last_data_at if entry else None
            if last_at is None:
                # Avoid flagging brand-new sessions too early
                if not self._has_minimum_runtime(
                    stream_data,
                    telemetry_snapshot,
                    inactivity_threshold=inactivity_threshold,
                ):
                    continue
                stale.add(stream)
                continue
            inactive_seconds = max(0.0, (now - last_at).total_seconds())
            if inactive_seconds >= inactivity_threshold:
                stale.add(stream)
        return stale

    def _has_minimum_runtime(
        self,
        stream_data: Mapping[str, StreamTelemetry],
        telemetry_snapshot: Mapping[str, Any],
        *,
        inactivity_threshold: float,
    ) -> bool:
        for entry in stream_data.values():
            if entry.telemetry_key is None:
                continue
            payload = telemetry_snapshot.get(entry.telemetry_key)
            if not isinstance(payload, Mapping):
                continue
            summary = payload.get("summary")
            if isinstance(summary, Mapping):
                runtime_seconds = summary.get("runtime_seconds")
                try:
                    if float(runtime_seconds) < inactivity_threshold:
                        return False
                except (TypeError, ValueError):
                    continue
        return True

    def _strategy_inactivity_threshold(
        self,
        strategy: BaseStrategy,
        demands: Iterable[StrategySubscriptionDemand],
    ) -> float:
        threshold = self._inactivity_threshold
        resolver = getattr(strategy, "_bar_inactivity_threshold_seconds", None)
        if callable(resolver):
            try:
                resolved = float(resolver())
                if resolved > 0:
                    threshold = max(threshold, resolved)
            except Exception:
                LOGGER.debug(
                    "Failed to read strategy inactivity threshold for %s",
                    getattr(strategy, "name", "<unknown>"),
                    exc_info=True,
                )
        max_interval_seconds = 0
        for demand in demands:
            if "bar" not in demand.streams:
                continue
            seconds = _interval_seconds(demand.timeframe)
            if seconds is None:
                continue
            max_interval_seconds = max(max_interval_seconds, seconds)
        if max_interval_seconds > 0:
            threshold = max(
                threshold,
                float(max_interval_seconds) * 2.0,
                120.0,
            )
        return threshold

    async def _recover_strategy(
        self,
        strategy: BaseStrategy,
        stale_streams: set[str],
        stream_data: Mapping[str, StreamTelemetry],
        *,
        now: datetime,
        inactivity_threshold: float,
    ) -> None:
        state = self._states.setdefault(strategy.name, RecoveryState())
        monotonic_now = asyncio.get_running_loop().time()
        if state.first_failure_at is None:
            state.first_failure_at = now
        if monotonic_now < state.next_retry_at:
            self._update_telemetry_metrics(strategy, state, stream_data)
            return

        if self._should_restart(state, now, inactivity_threshold=inactivity_threshold):
            restart_requested = await self._request_restart(strategy, state)
            if restart_requested:
                self._update_telemetry_metrics(strategy, state, stream_data)
                return

        action = self._select_action(state)
        success, reason = await self._perform_action(strategy, stale_streams, action)
        state.last_action = action
        state.last_action_at = now
        if success:
            # Count only consecutive failed recovery actions; successful recovery
            # attempts should not push the strategy toward forced restart.
            state.attempts = 0
            state.first_failure_at = None
            state.last_failure_reason = None
            state.restart_request_failed_at = None
        else:
            state.last_failure_reason = reason
            state.attempts += 1
        base_backoff = max(10.0, self._interval)
        if success:
            backoff = base_backoff
        else:
            backoff = min(300.0, base_backoff * (2 ** max(0, state.attempts - 1)))
        state.next_retry_at = monotonic_now + backoff
        state.next_retry_at_time = now + timedelta(seconds=backoff)
        self._update_telemetry_metrics(strategy, state, stream_data)

    def _select_action(self, state: RecoveryState) -> str:
        if state.last_action is None:
            return "listener_restart"
        if state.last_action == "listener_restart":
            return "subscription_refresh"
        if state.last_action == "subscription_refresh":
            return "reensure_subscription"
        return "listener_restart"

    async def _perform_action(
        self,
        strategy: BaseStrategy,
        streams: set[str],
        action: str,
    ) -> tuple[bool, str | None]:
        coordinator = self._resources.subscription_coordinator
        ready_check = getattr(coordinator, "market_data_ready", None) if coordinator is not None else None
        if callable(ready_check):
            try:
                ready, reason = await ready_check(strategy.name)
            except Exception:
                ready = True
                reason = None
            if ready is False:
                self._log_recovery_event(
                    strategy,
                    f"{action}_skipped",
                    streams,
                    str(reason or "market_data_unavailable"),
                )
                return False, str(reason or "market_data_unavailable")

        if action == "listener_restart":
            invoked = await self._runner.recover_strategy_streams(
                strategy.name, streams, reason="stream_inactivity"
            )
            if invoked:
                self._log_recovery_event(strategy, action, streams, None)
                return True, None
            return False, "strategy_recovery_unavailable"

        if coordinator is None:
            return False, "coordinator_unavailable"

        if action == "subscription_refresh":
            try:
                result = await coordinator.refresh_subscription_async(
                    strategy.name, timeout=5.0
                )
            except Exception:
                LOGGER.exception("Subscription refresh failed for %s", strategy.name)
                return False, "market_data_refresh_failed"
            if result.get("refreshed"):
                self._log_recovery_event(strategy, action, streams, None)
                return True, None
            reason = result.get("reason") or "market_data_refresh_failed"
            self._log_recovery_event(strategy, action, streams, reason)
            return False, reason

        if action == "reensure_subscription":
            demands = self._resources.derive_subscription_targets(strategy)
            if not demands:
                return False, "strategy_not_registered"
            metadata = dict(self._resources._strategy_metadata_payload(strategy.name))
            metadata.setdefault("strategy", strategy.name)
            success = True
            lock_failure = False
            for demand in demands:
                # Best-effort release before ensure. If the target is already missing,
                # release may return False; we still need to ensure it back.
                try:
                    released = await coordinator.release_strategy_subscription(
                        strategy.name,
                        demand,
                        lock_timeout=_RECOVERY_SUBSCRIPTION_LOCK_TIMEOUT,
                    )
                    if not released:
                        LOGGER.debug(
                            "Recovery release returned false for %s (%s, %s); proceeding with ensure",
                            strategy.name,
                            demand.symbol,
                            demand.timeframe,
                        )
                except Exception:
                    LOGGER.debug(
                        "Recovery release failed for %s (%s, %s); proceeding with ensure",
                        strategy.name,
                        demand.symbol,
                        demand.timeframe,
                        exc_info=True,
                    )
                try:
                    outcome = await coordinator.ensure(
                        strategy.name,
                        demand,
                        metadata=metadata,
                        lock_timeout=_RECOVERY_SUBSCRIPTION_LOCK_TIMEOUT,
                    )
                except Exception:
                    success = False
                else:
                    if not getattr(outcome, "success", False):
                        success = False
                        if getattr(outcome, "cause_code", None) == "market_data/lock_timeout":
                            lock_failure = True
            reason = None if success else (
                "subscription_reensure_lock_timeout"
                if lock_failure
                else "subscription_reensure_failed"
            )
            self._log_recovery_event(strategy, action, streams, reason)
            return success, reason

        return False, "unknown_recovery_action"

    def _should_restart(
        self,
        state: RecoveryState,
        now: datetime,
        *,
        inactivity_threshold: float,
    ) -> bool:
        if state.attempts >= self._recovery_max_attempts:
            return True
        if state.attempts <= 0:
            return False
        if state.first_failure_at is None:
            return False
        elapsed = (now - state.first_failure_at).total_seconds()
        restart_after = max(
            600.0,
            inactivity_threshold * self._recovery_max_attempts,
        )
        return elapsed >= restart_after

    async def _request_restart(self, strategy: BaseStrategy, state: RecoveryState) -> bool:
        now = datetime.now(timezone.utc)
        coordinator = self._resources.subscription_coordinator
        if coordinator is not None:
            try:
                ready, reason = await coordinator.market_data_ready(strategy.name)
            except Exception:
                ready = True
                reason = None
            if not ready:
                state.restart_request_failed_at = now
                self._log_recovery_event(
                    strategy,
                    "restart_skipped",
                    set(),
                    reason or "market_data_unavailable",
                )
                return False
        if state.restart_requested_at is not None:
            if (now - state.restart_requested_at).total_seconds() < 300:
                return True
        if state.restart_request_failed_at is not None:
            retry_after = max(self._interval, 30.0)
            if (now - state.restart_request_failed_at).total_seconds() < retry_after:
                return False
        url = self._restart_url or os.getenv("API_SERVICE_URL") or _DEFAULT_API_BASE_URL
        target = f"{url.rstrip('/')}/services/strategy/restart"
        payload = {
            "reason": "stream_recovery_failed",
            "source": "strategy:auto-recovery",
            "strategy": strategy.name,
        }
        try:
            async with httpx.AsyncClient(timeout=self._restart_timeout) as client:
                response = await client.post(target, json=payload)
                if response.status_code // 100 != 2:
                    LOGGER.warning(
                        "Restart request failed for strategy service: %s", response.text
                    )
                    state.restart_request_failed_at = now
                    self._log_recovery_event(
                        strategy,
                        "restart_request_failed",
                        set(),
                        f"http_status_{response.status_code}",
                    )
                    return False
        except Exception:
            LOGGER.exception("Failed to request strategy service restart")
            state.restart_request_failed_at = now
            self._log_recovery_event(
                strategy,
                "restart_request_failed",
                set(),
                "request_error",
            )
            return False
        state.restart_requested_at = now
        state.restart_request_failed_at = None
        self._log_recovery_event(strategy, "restart_requested", set(), None)
        return True

    def _log_recovery_event(
        self,
        strategy: BaseStrategy,
        action: str,
        streams: set[str],
        reason: str | None,
    ) -> None:
        telemetry = self._resources.runtime_telemetry
        if telemetry is None:
            return
        message = f"Recovery action '{action}' triggered"
        details = {
            "streams": sorted(streams),
            "action": action,
            "reason": reason,
        }
        try:
            telemetry.log_event(strategy.name, message, level="WARN", tone="warning", details=details)
        except Exception:
            LOGGER.debug("Failed to log recovery event to telemetry", exc_info=True)
        reporter = getattr(self._resources, "audit_reporter", None)
        if reporter is not None and getattr(reporter, "enabled", False):
            stage_name = "market_data_pipeline"
            reason_text = (reason or "").lower()
            if "gateway" in reason_text or "broker" in reason_text or "ib" in reason_text:
                stage_name = "broker_connectivity"
            symbols: list[str] = []
            for raw in (
                getattr(strategy, "symbol", None),
                getattr(strategy, "symbol2", None),
                getattr(strategy, "secondary_symbol", None),
            ):
                if isinstance(raw, str) and raw.strip():
                    symbol = raw.strip().upper()
                    if symbol not in symbols:
                        symbols.append(symbol)
            correlation_id = self._ensure_recovery_correlation_id(strategy.name)
            upstream_event_id = self._last_stale_event_ids.get(strategy.name)
            try:
                reporter.emit_nowait(
                    event_name=(
                        "strategy.stream.recovery_failed"
                        if reason
                        else "strategy.stream.recovery_action"
                    ),
                    stage=stage_name,
                    level="error" if reason else "info",
                    correlation_id=correlation_id,
                    upstream_event_id=upstream_event_id,
                    strategy_id=strategy.name,
                    symbols=symbols,
                    params={
                        "strategy_name": strategy.name,
                        "action": action,
                        "streams": sorted(streams),
                        "reason": reason,
                    },
                )
            except Exception:
                LOGGER.debug("Failed to emit recovery event to audit collector", exc_info=True)

    def _update_telemetry_metrics(
        self,
        strategy: BaseStrategy,
        state: RecoveryState,
        stream_data: Mapping[str, StreamTelemetry],
    ) -> None:
        telemetry = self._resources.runtime_telemetry
        if telemetry is None:
            return
        key = None
        for entry in stream_data.values():
            if entry.telemetry_key:
                key = entry.telemetry_key
                break
        if key is None:
            key = strategy.name
        updates = {
            "recovery_last_action": state.last_action,
            "recovery_attempts": state.attempts,
            "recovery_next_retry_at": (
                state.next_retry_at_time.isoformat()
                if state.next_retry_at_time is not None
                else None
            ),
            "recovery_last_failure": state.last_failure_reason,
        }
        try:
            telemetry.update_phase_metrics(key, "subscription", updates=updates)
        except Exception:
            LOGGER.debug("Failed to update recovery metrics", exc_info=True)

    def _reset_state(self, strategy_name: str) -> None:
        state = self._states.get(strategy_name)
        if state is not None:
            self._states.pop(strategy_name, None)
        self._recovery_correlation_ids.pop(strategy_name, None)
        self._last_stale_event_ids.pop(strategy_name, None)

    def _ensure_recovery_correlation_id(self, strategy_name: str) -> str:
        current = self._recovery_correlation_ids.get(strategy_name)
        if current:
            return current
        generated = f"stream-recovery:{strategy_name}:{uuid.uuid4().hex[:12]}"
        self._recovery_correlation_ids[strategy_name] = generated
        return generated
