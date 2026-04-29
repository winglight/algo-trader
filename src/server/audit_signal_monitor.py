from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Mapping
from urllib.parse import urlparse

import httpx

from .websocket import WebSocketHub


class AuditSignalMonitor:
    def __init__(self, app: Any, hub: WebSocketHub) -> None:
        self._app = app
        self._hub = hub
        self._lock = asyncio.Lock()
        self._running = False
        self._strategy_filter = "active"
        self._started_at: str | None = None
        self._last_pushed_at: str | None = None
        self._push_count = 0
        self._strategies: dict[str, dict[str, Any]] = {}
        self._strategy_alias_to_id: dict[str, str] = {}
        self._symbol_to_strategy_ids: dict[str, set[str]] = {}
        self._last_subscription_markers: dict[str, dict[str, str]] = {}
        self._last_signal_totals: dict[str, int] = {}
        self._last_risk_totals: dict[str, int] = {}
        self._last_order_totals: dict[str, int] = {}
        self._seen_strategy_order_ids: dict[str, set[str]] = {}
        self._refresh_stop = asyncio.Event()
        self._refresh_task: asyncio.Task[None] | None = None
        self._hub.add_broadcast_listener(self.on_event)

    async def close(self) -> None:
        await self._stop_refresh_task()
        self._hub.remove_broadcast_listener(self.on_event)

    async def start(self, *, strategy_filter: str = "active") -> dict[str, Any]:
        normalized = strategy_filter.strip().lower()
        if normalized not in {"active", "enabled"}:
            normalized = "active"
        async with self._lock:
            if self._running:
                return self._snapshot_locked()
            self._running = True
            self._strategy_filter = normalized
            now = datetime.now(timezone.utc).isoformat()
            self._started_at = now
            self._last_pushed_at = now
            self._push_count = 0
            self._strategies = {}
            self._strategy_alias_to_id = {}
            self._symbol_to_strategy_ids = {}
            self._last_subscription_markers = {}
            self._last_signal_totals = {}
            self._last_risk_totals = {}
            self._last_order_totals = {}
            self._seen_strategy_order_ids = {}
        await self._seed_strategies()
        await self._refresh_subscription_snapshot()
        await self._refresh_runtime_signals()
        async with self._lock:
            if self._running:
                now = datetime.now(timezone.utc).isoformat()
                self._last_pushed_at = now
                self._push_count = max(self._push_count, 1)
        return await self.snapshot()

    async def stop(self) -> dict[str, Any]:
        await self._stop_refresh_task()
        async with self._lock:
            self._running = False
            return self._snapshot_locked()

    async def snapshot(self) -> dict[str, Any]:
        async with self._lock:
            return self._snapshot_locked()

    async def on_event(self, event_type: str, payload: Any) -> None:
        if event_type == "audit.signal_monitor":
            return
        if event_type not in {
            "strategy.status",
            "strategy.metric",
            "strategy.market_data",
            "risk.alert",
            "risk.metric",
            "risk.status",
            "orders.status",
            "orders.fill",
        }:
            return
        if not isinstance(payload, Mapping):
            return
        snapshot: dict[str, Any] | None = None
        async with self._lock:
            if not self._running:
                return
            event_base = event_type.split("-", 1)[0]
            if event_base == "strategy.market_data":
                changed = self._apply_market_data_event(payload)
                if not changed:
                    return
                snapshot = self._snapshot_locked()
            else:
                strategy_id = self._resolve_strategy_id(payload)
                if strategy_id is None and event_type.startswith("strategy."):
                    strategy_id = self._register_from_strategy_event(payload)
                if not strategy_id:
                    return
                strategy = self._strategies.get(strategy_id)
                if strategy is None:
                    strategy = self._new_strategy_state(strategy_id, payload)
                    if self._strategy_filter == "active" and not strategy["active"]:
                        return
                    if not strategy["enabled"]:
                        return
                    self._strategies[strategy_id] = strategy
                    self._register_strategy_aliases(strategy)
                self._sync_strategy_state_fields(strategy, payload)
                event_time = self._extract_event_time(payload)
                details = list(strategy.get("details") or [])
                changed = False
                signal_delta = 0
                signal_total = self._extract_signal_total(payload)
                if signal_total is not None:
                    if strategy_id not in self._last_signal_totals:
                        self._last_signal_totals[strategy_id] = signal_total
                    else:
                        previous_total = self._last_signal_totals.get(strategy_id, 0)
                        self._last_signal_totals[strategy_id] = max(previous_total, signal_total)
                        signal_delta = max(signal_total - previous_total, 0)
                stage = self._stage_from_event(event_type)
                if stage == "subscription":
                    strategy["subscription_healthy_count"] = int(strategy.get("subscription_healthy_count") or 0) + 1
                    strategy["last_subscription_at"] = event_time
                    details.append(self._build_detail(event_time, "subscription", event_type, payload))
                    changed = True
                elif stage == "risk":
                    strategy["risk_count"] = int(strategy.get("risk_count") or 0) + 1
                    strategy["last_risk_at"] = event_time
                    details.append(self._build_detail(event_time, "risk", event_type, payload))
                    changed = True
                elif stage == "order":
                    if self._is_strategy_order_event(payload):
                        order_token = self._resolve_order_token(payload)
                        seen = self._seen_strategy_order_ids.setdefault(strategy_id, set())
                        is_new_order = order_token is None or order_token not in seen
                        if order_token is not None:
                            seen.add(order_token)
                        if is_new_order:
                            strategy["order_count"] = int(strategy.get("order_count") or 0) + 1
                            strategy["last_order_at"] = event_time
                            details.append(self._build_detail(event_time, "order", event_type, payload))
                            changed = True
                else:
                    if signal_delta > 0:
                        strategy["signal_count"] = int(strategy.get("signal_count") or 0) + signal_delta
                        strategy["last_signal_at"] = self._extract_last_triggered_at(payload) or event_time
                        details.append(self._build_detail(event_time, "signal", event_type, payload))
                        changed = True
                    elif event_type == "strategy.status":
                        strategy["latest_status"] = "status"
                        changed = True
                if not changed:
                    return
                details = details[-200:]
                strategy["details"] = details
                strategy["push_count"] = int(strategy.get("push_count") or 0) + 1
                strategy["latest_status"] = stage
                self._last_pushed_at = event_time
                self._push_count += 1
                snapshot = self._snapshot_locked()
        if snapshot is not None:
            await self._hub.broadcast("audit.signal_monitor", snapshot)

    def _snapshot_locked(self) -> dict[str, Any]:
        rows = sorted(self._strategies.values(), key=lambda item: str(item.get("strategy_name") or ""))
        return {
            "running": self._running,
            "monitor_started_at": self._started_at,
            "monitor_last_pushed_at": self._last_pushed_at,
            "monitor_push_count": self._push_count,
            "strategy_filter": self._strategy_filter,
            "summary": {
                "strategy_count": len(rows),
                "subscription_healthy_total": sum(int(item.get("subscription_healthy_count") or 0) for item in rows),
                "signal_total": sum(int(item.get("signal_count") or 0) for item in rows),
                "risk_total": sum(int(item.get("risk_count") or 0) for item in rows),
                "order_total": sum(int(item.get("order_count") or 0) for item in rows),
            },
            "strategies": rows,
        }

    def _normalize_alias(self, value: Any) -> str | None:
        if value is None:
            return None
        candidate = str(value).strip().lower()
        return candidate or None

    def _resolve_strategy_id(self, payload: Mapping[str, Any]) -> str | None:
        direct_id = self._normalize_alias(payload.get("strategy_id"))
        if direct_id and direct_id in self._strategies:
            return direct_id
        for key in ("strategy", "strategy_name", "name"):
            alias = self._normalize_alias(payload.get(key))
            if not alias:
                continue
            mapped = self._strategy_alias_to_id.get(alias)
            if mapped:
                return mapped
        if direct_id and direct_id in self._strategy_alias_to_id:
            return self._strategy_alias_to_id[direct_id]
        return None

    def _register_from_strategy_event(self, payload: Mapping[str, Any]) -> str | None:
        strategy_name = self._normalize_alias(payload.get("strategy_name") or payload.get("name"))
        if not strategy_name:
            return None
        strategy_id = self._normalize_alias(payload.get("strategy_id") or payload.get("id")) or strategy_name
        if strategy_id in self._strategies:
            return strategy_id
        state = self._new_strategy_state(strategy_id, payload)
        if self._strategy_filter == "active" and not state["active"]:
            return None
        if not state["enabled"]:
            return None
        self._strategies[strategy_id] = state
        self._register_strategy_aliases(state)
        return strategy_id

    def _new_strategy_state(self, strategy_key: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        strategy_name = str(payload.get("strategy_name") or payload.get("name") or strategy_key)
        strategy_type = str(payload.get("strategy_type") or "")
        active = bool(payload.get("active", True))
        enabled = bool(payload.get("enabled", True))
        return {
            "strategy_id": strategy_key,
            "strategy_name": strategy_name,
            "strategy_type": strategy_type,
            "symbol": str(payload.get("symbol") or "").strip() or None,
            "primary_symbol": str(payload.get("primary_symbol") or "").strip() or None,
            "secondary_symbol": str(payload.get("secondary_symbol") or "").strip() or None,
            "active": active,
            "enabled": enabled,
            "push_count": 0,
            "subscription_healthy_count": 0,
            "signal_count": 0,
            "risk_count": 0,
            "order_count": 0,
            "last_subscription_at": None,
            "last_signal_at": None,
            "last_risk_at": None,
            "last_order_at": None,
            "latest_status": "idle",
            "details": [],
        }

    def _build_detail(
        self,
        event_time: str,
        stage: str,
        event_type: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        return {
            "time": event_time,
            "stage": stage,
            "message": event_type,
            "metadata": dict(payload),
        }

    def _sync_strategy_state_fields(
        self, strategy: dict[str, Any], payload: Mapping[str, Any]
    ) -> None:
        for key, target in (("strategy_name", "strategy_name"), ("name", "strategy_name"), ("strategy_type", "strategy_type")):
            value = payload.get(key)
            if value is None:
                continue
            text = str(value).strip()
            if text:
                strategy[target] = text
        for key in ("symbol", "primary_symbol", "secondary_symbol"):
            value = payload.get(key)
            if value is None:
                continue
            text = str(value).strip()
            if text:
                strategy[key] = text
        if "active" in payload:
            strategy["active"] = bool(payload.get("active"))
        if "enabled" in payload:
            strategy["enabled"] = bool(payload.get("enabled"))

    def _extract_event_time(self, payload: Mapping[str, Any]) -> str:
        for key in ("timestamp", "event_time", "updated_at", "updatedAt"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return datetime.now(timezone.utc).isoformat()

    def _extract_signal_total(self, payload: Mapping[str, Any]) -> int | None:
        signals_value = payload.get("signals")
        if isinstance(signals_value, list):
            return len(signals_value)
        direct_keys = ("signals_generated", "signals_emitted", "signals", "trigger_count")
        for key in direct_keys:
            value = payload.get(key)
            parsed = self._coerce_int(value)
            if parsed is not None:
                return parsed
        telemetry = payload.get("telemetry")
        if isinstance(telemetry, Mapping):
            summary = telemetry.get("summary")
            if isinstance(summary, Mapping):
                buy_signals = self._coerce_int(summary.get("buy_signals")) or 0
                sell_signals = self._coerce_int(summary.get("sell_signals")) or 0
                if buy_signals or sell_signals:
                    return buy_signals + sell_signals
                for key in ("signals_emitted", "signals_generated", "signals"):
                    parsed = self._coerce_int(summary.get(key))
                    if parsed is not None:
                        return parsed
            metrics = telemetry.get("metrics")
            if isinstance(metrics, Mapping):
                for key in ("signals_generated", "signals_emitted", "signals"):
                    parsed = self._coerce_int(metrics.get(key))
                    if parsed is not None:
                        return parsed
        runtime = payload.get("runtime")
        if isinstance(runtime, Mapping):
            telemetry_runtime = runtime.get("telemetry")
            if isinstance(telemetry_runtime, Mapping):
                summary_runtime = telemetry_runtime.get("summary")
                if isinstance(summary_runtime, Mapping):
                    buy_signals = self._coerce_int(summary_runtime.get("buy_signals")) or 0
                    sell_signals = self._coerce_int(summary_runtime.get("sell_signals")) or 0
                    if buy_signals or sell_signals:
                        return buy_signals + sell_signals
                    for key in ("signals_emitted", "signals_generated", "signals", "trigger_count"):
                        parsed = self._coerce_int(summary_runtime.get(key))
                        if parsed is not None:
                            return parsed
        return None

    def _extract_phase(self, runtime: Mapping[str, Any], phase_name: str) -> Mapping[str, Any] | None:
        telemetry = runtime.get("telemetry")
        if not isinstance(telemetry, Mapping):
            return None
        phases = telemetry.get("phases")
        if not isinstance(phases, list):
            return None
        for phase in phases:
            if not isinstance(phase, Mapping):
                continue
            if str(phase.get("name") or "") == phase_name:
                return phase
        return None

    def _extract_phase_metric_count(self, phase: Mapping[str, Any] | None, *keys: str) -> int | None:
        if not isinstance(phase, Mapping):
            return None
        metrics = phase.get("metrics")
        if not isinstance(metrics, Mapping):
            return None
        for key in keys:
            parsed = self._coerce_int(metrics.get(key))
            if parsed is not None:
                return parsed
        return None

    def _extract_phase_metric_text(self, phase: Mapping[str, Any] | None, *keys: str) -> str | None:
        if not isinstance(phase, Mapping):
            return None
        metrics = phase.get("metrics")
        if not isinstance(metrics, Mapping):
            return None
        for key in keys:
            value = metrics.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    def _extract_last_triggered_at(self, payload: Mapping[str, Any]) -> str | None:
        for key in ("last_triggered_at", "lastSignalAt", "last_signal_at"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        telemetry = payload.get("telemetry")
        if isinstance(telemetry, Mapping):
            summary = telemetry.get("summary")
            if isinstance(summary, Mapping):
                for key in ("last_signal_at", "lastSignalAt"):
                    value = summary.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
        return None

    def _coerce_int(self, value: Any) -> int | None:
        if value is None:
            return None
        try:
            parsed = int(value)
        except Exception:
            return None
        if parsed < 0:
            return None
        return parsed

    def _is_strategy_order_event(self, payload: Mapping[str, Any]) -> bool:
        order_source = payload.get("order_source")
        if order_source is None:
            return False
        source = str(order_source).strip().lower()
        return source == "strategy"

    def _resolve_order_token(self, payload: Mapping[str, Any]) -> str | None:
        for key in ("id", "order_id", "client_order_id", "command_id"):
            value = payload.get(key)
            if value is None:
                continue
            token = str(value).strip()
            if token:
                return token
        return None

    async def _start_refresh_task(self) -> None:
        if self._refresh_task is not None and not self._refresh_task.done():
            return
        self._refresh_stop.clear()
        self._refresh_task = asyncio.create_task(self._refresh_loop(), name="audit-signal-monitor-refresh")

    async def _stop_refresh_task(self) -> None:
        self._refresh_stop.set()
        if self._refresh_task is None:
            return
        self._refresh_task.cancel()
        try:
            await self._refresh_task
        except asyncio.CancelledError:
            pass
        finally:
            self._refresh_task = None

    async def _refresh_loop(self) -> None:
        while not self._refresh_stop.is_set():
            try:
                await self._refresh_subscription_snapshot()
                await self._refresh_runtime_signals()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            try:
                await asyncio.wait_for(self._refresh_stop.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                continue

    async def _refresh_subscription_snapshot(self) -> None:
        strategy_client = getattr(self._app.state, "strategy_client", None)
        if strategy_client is None:
            return
        try:
            snapshot = await strategy_client.get_market_data_snapshot()
        except Exception:
            return
        subscriptions = snapshot.get("subscriptions")
        if not isinstance(subscriptions, list):
            return
        broadcast_needed = False
        now = datetime.now(timezone.utc).isoformat()
        async with self._lock:
            if not self._running:
                return
            for entry in subscriptions:
                if not isinstance(entry, Mapping):
                    continue
                symbol = self._normalize_alias(entry.get("symbol") or entry.get("id"))
                if not symbol:
                    continue
                strategy_ids = sorted(self._symbol_to_strategy_ids.get(symbol, set()))
                if not strategy_ids:
                    continue
                refreshed_at = entry.get("updated_at") or entry.get("updatedAt") or entry.get("refreshed_at")
                marker_value = str(refreshed_at).strip() if refreshed_at is not None else ""
                if not marker_value:
                    marker_value = str(entry.get("subscribed_at") or entry.get("startedAt") or now)
                event_time = marker_value or now
                for strategy_id in strategy_ids:
                    strategy = self._strategies.get(strategy_id)
                    if strategy is None:
                        continue
                    markers = self._last_subscription_markers.setdefault(strategy_id, {})
                    previous = markers.get(symbol)
                    if previous == marker_value:
                        continue
                    markers[symbol] = marker_value
                    strategy["subscription_healthy_count"] = int(strategy.get("subscription_healthy_count") or 0) + 1
                    strategy["last_subscription_at"] = event_time
                    details = list(strategy.get("details") or [])
                    details.append(
                        self._build_detail(
                            event_time,
                            "subscription",
                            "strategy.market_data.snapshot",
                            {"symbol": symbol, "refreshed_at": refreshed_at},
                        )
                    )
                    strategy["details"] = details[-200:]
                    strategy["push_count"] = int(strategy.get("push_count") or 0) + 1
                    strategy["latest_status"] = "subscription"
                    broadcast_needed = True
            if not broadcast_needed:
                return
            self._last_pushed_at = now
            self._push_count += 1
            snapshot_payload = self._snapshot_locked()
        await self._hub.broadcast("audit.signal_monitor", snapshot_payload)

    async def _refresh_runtime_signals(self) -> None:
        strategy_client = getattr(self._app.state, "strategy_client", None)
        if strategy_client is None:
            return
        async with self._lock:
            if not self._running:
                return
            strategy_ids = [strategy_id for strategy_id, state in self._strategies.items() if state.get("enabled")]
        if not strategy_ids:
            return
        runtime_samples: dict[str, dict[str, Any]] = {}
        for strategy_id in strategy_ids:
            try:
                payload = await strategy_client.get_runtime_detail(strategy_id, refresh=True)
            except Exception:
                continue
            runtime = payload.get("runtime") if isinstance(payload, Mapping) else None
            if not isinstance(runtime, Mapping):
                runtime = payload if isinstance(payload, Mapping) else {}
            telemetry = runtime.get("telemetry")
            if not isinstance(telemetry, Mapping):
                continue
            signal_phase = self._extract_phase(runtime, "signal_generation")
            execution_phase = self._extract_phase(runtime, "execution")
            signal_total = self._extract_signal_total(runtime)
            signal_total = max(
                signal_total or 0,
                self._extract_phase_metric_count(
                    signal_phase,
                    "signals_generated",
                    "signals_emitted",
                    "signals",
                    "trigger_count",
                )
                or 0,
            )
            signal_time = self._extract_last_triggered_at(runtime) or self._extract_phase_metric_text(
                signal_phase,
                "last_signal_at",
                "last_triggered_at",
            )
            risk_total = self._extract_phase_metric_count(
                execution_phase,
                "risk_evaluation_count",
                "risk_count",
            )
            risk_time = self._extract_phase_metric_text(
                execution_phase,
                "last_order_at",
                "last_risk_at",
            )
            order_total = self._extract_phase_metric_count(
                execution_phase,
                "orders_submitted_count",
                "order_count",
            )
            order_time = self._extract_phase_metric_text(
                execution_phase,
                "last_order_at",
            )
            runtime_samples[strategy_id] = {
                "signal_total": signal_total,
                "signal_time": signal_time,
                "risk_total": risk_total,
                "risk_time": risk_time,
                "order_total": order_total,
                "order_time": order_time,
            }
        if not runtime_samples:
            return
        now = datetime.now(timezone.utc).isoformat()
        changed = False
        async with self._lock:
            if not self._running:
                return
            for strategy_id, sample in runtime_samples.items():
                signal_total = int(sample.get("signal_total") or 0)
                signal_time = sample.get("signal_time")
                risk_total = self._coerce_int(sample.get("risk_total"))
                risk_time = sample.get("risk_time")
                order_total = self._coerce_int(sample.get("order_total"))
                order_time = sample.get("order_time")
                strategy = self._strategies.get(strategy_id)
                if strategy is None:
                    continue
                previous_total = self._last_signal_totals.get(strategy_id)
                if previous_total is None:
                    self._last_signal_totals[strategy_id] = signal_total
                    if signal_total > int(strategy.get("signal_count") or 0):
                        strategy["signal_count"] = signal_total
                        if signal_time:
                            strategy["last_signal_at"] = signal_time
                        elif signal_total > 0:
                            strategy["last_signal_at"] = now
                        strategy["latest_status"] = "signal"
                        strategy["push_count"] = int(strategy.get("push_count") or 0) + 1
                        changed = True
                else:
                    self._last_signal_totals[strategy_id] = max(previous_total, signal_total)
                    if signal_total > previous_total:
                        delta = signal_total - previous_total
                        strategy["signal_count"] = int(strategy.get("signal_count") or 0) + delta
                        strategy["last_signal_at"] = signal_time or now
                        details = list(strategy.get("details") or [])
                        details.append(
                            self._build_detail(
                                signal_time or now,
                                "signal",
                                "strategy.runtime.signal_generation",
                                {"signals_generated": signal_total, "delta": delta},
                            )
                        )
                        strategy["details"] = details[-200:]
                        strategy["latest_status"] = "signal"
                        strategy["push_count"] = int(strategy.get("push_count") or 0) + 1
                        changed = True
                    elif signal_total > int(strategy.get("signal_count") or 0):
                        strategy["signal_count"] = signal_total
                        changed = True
                if risk_total is not None:
                    previous_risk = self._last_risk_totals.get(strategy_id)
                    if previous_risk is None:
                        self._last_risk_totals[strategy_id] = risk_total
                        if risk_total > int(strategy.get("risk_count") or 0):
                            strategy["risk_count"] = risk_total
                            if risk_time:
                                strategy["last_risk_at"] = risk_time
                            changed = True
                    else:
                        self._last_risk_totals[strategy_id] = max(previous_risk, risk_total)
                        if risk_total > previous_risk:
                            delta = risk_total - previous_risk
                            strategy["risk_count"] = int(strategy.get("risk_count") or 0) + delta
                            strategy["last_risk_at"] = risk_time or now
                            details = list(strategy.get("details") or [])
                            details.append(
                                self._build_detail(
                                    risk_time or now,
                                    "risk",
                                    "strategy.runtime.execution",
                                    {"risk_evaluation_count": risk_total, "delta": delta},
                                )
                            )
                            strategy["details"] = details[-200:]
                            strategy["latest_status"] = "risk"
                            strategy["push_count"] = int(strategy.get("push_count") or 0) + 1
                            changed = True
                        elif risk_total > int(strategy.get("risk_count") or 0):
                            strategy["risk_count"] = risk_total
                            changed = True
                if order_total is not None:
                    previous_order = self._last_order_totals.get(strategy_id)
                    if previous_order is None:
                        self._last_order_totals[strategy_id] = order_total
                        if order_total > int(strategy.get("order_count") or 0):
                            strategy["order_count"] = order_total
                            if order_time:
                                strategy["last_order_at"] = order_time
                            changed = True
                    else:
                        self._last_order_totals[strategy_id] = max(previous_order, order_total)
                        if order_total > previous_order:
                            delta = order_total - previous_order
                            strategy["order_count"] = int(strategy.get("order_count") or 0) + delta
                            strategy["last_order_at"] = order_time or now
                            details = list(strategy.get("details") or [])
                            details.append(
                                self._build_detail(
                                    order_time or now,
                                    "order",
                                    "strategy.runtime.execution",
                                    {"orders_submitted_count": order_total, "delta": delta},
                                )
                            )
                            strategy["details"] = details[-200:]
                            strategy["latest_status"] = "order"
                            strategy["push_count"] = int(strategy.get("push_count") or 0) + 1
                            changed = True
                        elif order_total > int(strategy.get("order_count") or 0):
                            strategy["order_count"] = order_total
                            changed = True
            if not changed:
                return
            self._last_pushed_at = now
            self._push_count += 1
            snapshot_payload = self._snapshot_locked()
        await self._hub.broadcast("audit.signal_monitor", snapshot_payload)

    def _apply_market_data_event(self, payload: Mapping[str, Any]) -> bool:
        symbol = self._normalize_alias(payload.get("symbol") or payload.get("id"))
        if not symbol:
            return False
        strategy_ids = sorted(self._symbol_to_strategy_ids.get(symbol, set()))
        if not strategy_ids:
            return False
        event_time = self._extract_event_time(payload)
        changed = False
        for strategy_id in strategy_ids:
            strategy = self._strategies.get(strategy_id)
            if strategy is None:
                continue
            self._sync_strategy_state_fields(strategy, payload)
            strategy["subscription_healthy_count"] = int(strategy.get("subscription_healthy_count") or 0) + 1
            strategy["last_subscription_at"] = event_time
            details = list(strategy.get("details") or [])
            details.append(self._build_detail(event_time, "subscription", "strategy.market_data", payload))
            strategy["details"] = details[-200:]
            strategy["push_count"] = int(strategy.get("push_count") or 0) + 1
            strategy["latest_status"] = "subscription"
            changed = True
        if changed:
            self._last_pushed_at = event_time
            self._push_count += 1
        return changed

    def _register_strategy_aliases(self, strategy: Mapping[str, Any]) -> None:
        strategy_id = self._normalize_alias(strategy.get("strategy_id"))
        if strategy_id:
            self._strategy_alias_to_id[strategy_id] = strategy_id
        for key in ("strategy_name", "name"):
            alias = self._normalize_alias(strategy.get(key))
            if alias and strategy_id:
                self._strategy_alias_to_id[alias] = strategy_id
        for symbol_key in ("symbol", "primary_symbol", "secondary_symbol"):
            symbol_alias = self._normalize_alias(strategy.get(symbol_key))
            if symbol_alias and strategy_id:
                self._symbol_to_strategy_ids.setdefault(symbol_alias, set()).add(strategy_id)

    def _stage_from_event(self, event_type: str) -> str:
        if event_type == "strategy.market_data":
            return "subscription"
        if event_type.startswith("risk."):
            return "risk"
        if event_type.startswith("orders."):
            return "order"
        return "signal"

    async def _seed_strategies(self) -> None:
        items: list[Mapping[str, Any]] = []
        strategy_client = getattr(self._app.state, "strategy_client", None)
        if strategy_client is not None:
            try:
                listing = await strategy_client.list_strategies(compact=True)
                if hasattr(listing, "strategies"):
                    raw_items = getattr(listing, "strategies", []) or []
                elif isinstance(listing, Mapping):
                    raw_items = listing.get("strategies") or listing.get("items") or []
                else:
                    raw_items = []
                if isinstance(raw_items, list):
                    items = [item.model_dump() if hasattr(item, "model_dump") else item for item in raw_items if isinstance(item, Mapping) or hasattr(item, "model_dump")]
            except Exception:
                items = []
        if not items:
            base_url = self._resolve_strategy_base_url()
            if not base_url:
                return
            timeout = httpx.Timeout(8.0)
            try:
                async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
                    response = await client.get("/strategies", params={"compact": "true"})
                    response.raise_for_status()
                    payload = response.json()
            except Exception:
                return
            if isinstance(payload, Mapping):
                raw = payload.get("strategies") or payload.get("items")
                if isinstance(raw, list):
                    items = [item for item in raw if isinstance(item, Mapping)]
        async with self._lock:
            if not self._running:
                return
            for item in items:
                enabled = bool(item.get("enabled"))
                active = bool(item.get("active"))
                if not enabled:
                    continue
                if self._strategy_filter == "active" and not active:
                    continue
                strategy_id = self._normalize_alias(item.get("id"))
                if not strategy_id:
                    continue
                state = self._new_strategy_state(strategy_id, item)
                self._strategies[strategy_id] = state
                self._register_strategy_aliases(state)

    def _resolve_strategy_base_url(self) -> str | None:
        settings = getattr(self._app.state, "settings", None)
        configured = getattr(settings, "strategy_service_url", None)
        if isinstance(configured, str) and configured.strip():
            return configured.strip().rstrip("/")
        registry = getattr(self._app.state, "service_registry", None)
        if registry is not None:
            try:
                service = registry.get("strategy")
            except Exception:
                service = None
            if service is not None:
                health_url = getattr(service, "health_url", None)
                if isinstance(health_url, str) and health_url.strip():
                    parsed = urlparse(health_url)
                    if parsed.scheme and parsed.netloc:
                        path = (parsed.path or "").rstrip("/")
                        if path.endswith("/healthz"):
                            path = path[: -len("/healthz")]
                        return f"{parsed.scheme}://{parsed.netloc}{path}".rstrip("/")
        return None
