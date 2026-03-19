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
        self._hub.add_broadcast_listener(self.on_event)

    async def close(self) -> None:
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
        await self._seed_strategies()
        return await self.snapshot()

    async def stop(self) -> dict[str, Any]:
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
        async with self._lock:
            if not self._running:
                return
            strategy_key = self._resolve_strategy_key(payload)
            if not strategy_key:
                return
            strategy = self._strategies.get(strategy_key)
            if strategy is None:
                strategy = self._new_strategy_state(strategy_key, payload)
                if self._strategy_filter == "active" and not strategy["active"]:
                    return
                if not strategy["enabled"]:
                    return
                self._strategies[strategy_key] = strategy
            stage = self._stage_from_event(event_type)
            now = datetime.now(timezone.utc).isoformat()
            detail = {
                "time": now,
                "stage": stage,
                "message": event_type,
                "metadata": dict(payload),
            }
            details = list(strategy.get("details") or [])
            details.append(detail)
            details = details[-200:]
            strategy["details"] = details
            strategy["push_count"] = int(strategy.get("push_count") or 0) + 1
            if stage == "subscription":
                strategy["subscription_healthy_count"] = int(strategy.get("subscription_healthy_count") or 0) + 1
                strategy["last_subscription_at"] = now
            elif stage == "signal":
                strategy["signal_count"] = int(strategy.get("signal_count") or 0) + 1
                strategy["last_signal_at"] = now
            elif stage == "risk":
                strategy["risk_count"] = int(strategy.get("risk_count") or 0) + 1
                strategy["last_risk_at"] = now
            elif stage == "order":
                strategy["order_count"] = int(strategy.get("order_count") or 0) + 1
                strategy["last_order_at"] = now
            strategy["latest_status"] = stage
            self._last_pushed_at = now
            self._push_count += 1
            snapshot = self._snapshot_locked()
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

    def _resolve_strategy_key(self, payload: Mapping[str, Any]) -> str | None:
        for key in ("strategy_id", "strategy", "strategy_name", "name", "id"):
            value = payload.get(key)
            if value is None:
                continue
            candidate = str(value).strip()
            if candidate:
                return candidate
        return None

    def _new_strategy_state(self, strategy_key: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        strategy_name = str(payload.get("strategy_name") or payload.get("name") or strategy_key)
        strategy_type = str(payload.get("strategy_type") or "")
        active = bool(payload.get("active", True))
        enabled = bool(payload.get("enabled", True))
        return {
            "strategy_id": strategy_key,
            "strategy_name": strategy_name,
            "strategy_type": strategy_type,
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

    def _stage_from_event(self, event_type: str) -> str:
        if event_type == "strategy.market_data":
            return "subscription"
        if event_type.startswith("risk."):
            return "risk"
        if event_type.startswith("orders."):
            return "order"
        return "signal"

    async def _seed_strategies(self) -> None:
        base_url = self._resolve_strategy_base_url()
        if not base_url:
            return
        timeout = httpx.Timeout(8.0)
        try:
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
                response = await client.get("/strategies")
                response.raise_for_status()
                payload = response.json()
        except Exception:
            return
        items: list[Mapping[str, Any]] = []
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
                strategy_id = str(item.get("id") or "").strip()
                if not strategy_id:
                    continue
                self._strategies[strategy_id] = self._new_strategy_state(strategy_id, item)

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
