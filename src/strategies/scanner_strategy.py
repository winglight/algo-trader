"""Scanner orchestration strategy implementation."""

from __future__ import annotations

import asyncio
import inspect
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, MutableMapping, Sequence

from src.strategy.base import BaseStrategy, StrategyError
from src.strategy.metrics import StrategyPerformanceService
from src.strategy.types import StrategyIdentifier, normalize_strategy_identifier
from src.strategy.scanner.engine import IBScannerClient
from src.strategy.scanner.models import (
    ScannerScheduleConfig,
    ScannerSelection,
    ScannerSubscriptionSpec,
)

__all__ = ["ScannerStrategy"]


def _sanitize_for_snapshot(value: Any, *, depth: int = 0, max_depth: int = 4) -> Any:
    """Best-effort conversion of arbitrary values to JSON-safe payloads."""

    if depth > max_depth:
        return repr(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        else:
            value = value.astimezone(timezone.utc)
        return value.isoformat()
    if isinstance(value, Mapping):
        serialised: dict[str, Any] = {}
        for key, item in list(value.items())[:25]:
            serialised[str(key)] = _sanitize_for_snapshot(
                item, depth=depth + 1, max_depth=max_depth
            )
        return serialised
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [
            _sanitize_for_snapshot(item, depth=depth + 1, max_depth=max_depth)
            for item in list(value)[:25]
        ]
    return repr(value)


def _coerce_schedule(value: ScannerScheduleConfig | Mapping[str, Any]) -> ScannerScheduleConfig:
    if isinstance(value, ScannerScheduleConfig):
        return value
    if isinstance(value, Mapping):
        return ScannerScheduleConfig.from_mapping(value)
    raise StrategyError("schedule must be a ScannerScheduleConfig or mapping")


def _coerce_subscription(
    value: ScannerSubscriptionSpec | Mapping[str, Any]
) -> ScannerSubscriptionSpec:
    if isinstance(value, ScannerSubscriptionSpec):
        return value
    if isinstance(value, Mapping):
        return ScannerSubscriptionSpec.from_mapping(value)
    raise StrategyError(
        "scanner_spec must be a ScannerSubscriptionSpec or mapping"
    )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(slots=True, kw_only=True)
class ScannerStrategy(BaseStrategy):
    """Parent strategy coordinating IB scanner selections and child strategies."""

    scanner_spec: ScannerSubscriptionSpec | Mapping[str, Any]
    schedule: ScannerScheduleConfig | Mapping[str, Any]
    child_strategy_type: str
    child_parameters: Mapping[str, Any] = field(default_factory=dict)
    max_children: int = 3
    selection_limit: int = 3
    run_on_start: bool = False

    ib_scanner_client: IBScannerClient | None = field(
        init=False, default=None, repr=False
    )
    scanner_scheduler: Any | None = field(init=False, default=None, repr=False)
    child_controller: Any | None = field(init=False, default=None, repr=False)
    performance_service: StrategyPerformanceService | None = field(
        init=False, default=None, repr=False
    )

    _scan_lock: asyncio.Lock = field(
        init=False, default_factory=asyncio.Lock, repr=False
    )
    _scheduler_registered: bool = field(init=False, default=False, repr=False)
    _runtime_snapshot: MutableMapping[str, Any] = field(
        init=False, default_factory=dict, repr=False
    )

    def __post_init__(self) -> None:  # noqa: D401 - Base docstring inherited
        super().__post_init__()
        schedule = _coerce_schedule(self.schedule)
        object.__setattr__(self, "schedule", schedule)
        spec = _coerce_subscription(self.scanner_spec)
        object.__setattr__(self, "scanner_spec", spec)

        strategy_type = (self.child_strategy_type or "").strip()
        if not strategy_type:
            raise StrategyError("child_strategy_type must be provided")
        object.__setattr__(self, "child_strategy_type", strategy_type)

        if not isinstance(self.child_parameters, Mapping):
            raise StrategyError("child_parameters must be a mapping")
        object.__setattr__(self, "child_parameters", dict(self.child_parameters))

        if self.max_children <= 0:
            raise StrategyError("max_children must be a positive integer")
        if self.selection_limit <= 0:
            raise StrategyError("selection_limit must be a positive integer")
        if self.selection_limit > self.max_children:
            self.logger.warning(
                "selection_limit (%s) greater than max_children (%s); clipping",
                self.selection_limit,
                self.max_children,
            )
            object.__setattr__(self, "selection_limit", self.max_children)

        scanner_snapshot = {
            "status": "created",
            "child_strategy_type": strategy_type,
            "max_children": self.max_children,
            "selection_limit": self.selection_limit,
        }
        self._runtime_snapshot["scanner"] = scanner_snapshot

    # ------------------------------------------------------------------
    async def on_start(self) -> None:
        scheduler = getattr(self, "scanner_scheduler", None)
        if scheduler is None:
            message = "scanner_scheduler dependency is not configured"
            self.logger.error(message)
            raise StrategyError(message)

        strategy_id = self._strategy_identifier()
        metadata = {
            "strategy_name": self.name,
            "child_strategy_type": self.child_strategy_type,
            "selection_limit": self.selection_limit,
            "max_children": self.max_children,
        }
        try:
            await scheduler.register(
                strategy_id,
                self.schedule,
                metadata=metadata,
                run_immediately=False,
            )
            self._scheduler_registered = True
            self.logger.info(
                "Registered scanner schedule for %s", strategy_id
            )
        except Exception as exc:  # pragma: no cover - defensive
            self.logger.exception(
                "Failed to register scanner schedule for %s: %s",
                strategy_id,
                exc,
            )
            raise StrategyError("failed to register scanner schedule") from exc

        await self._update_snapshot(
            {
                "status": "running",
                "last_error": None,
                "last_updated": _now_iso(),
            }
        )

        if self.run_on_start:
            self.logger.info(
                "run_on_start enabled for %s; executing initial scan", strategy_id
            )
            await self.run_scan(reason="startup")

    # ------------------------------------------------------------------
    async def on_stop(self) -> None:
        await self._unregister_schedule()
        await self._shutdown_children()
        await self._update_snapshot(
            {
                "status": "stopped",
                "last_stopped": _now_iso(),
            }
        )

    # ------------------------------------------------------------------
    async def on_market_event(self, event: Mapping[str, Any]) -> None:
        if not isinstance(event, Mapping):
            self.logger.debug("Ignoring non-mapping market event: %r", event)
            return

        event_type = str(event.get("type") or event.get("event") or "").lower()
        if event_type == "scanner.tick":
            payload = self._extract_payload(event)
            reason = payload.get("reason") or event.get("reason") or "schedule"
            triggered_at = payload.get("triggered_at") or event.get("triggered_at")
            metadata = payload.get("metadata") or event.get("metadata")
            await self.run_scan(
                reason=str(reason),
                triggered_at=triggered_at,
                metadata=metadata,
            )
            return

        if event_type.startswith("child."):
            await self._handle_child_event(event)
            return

        self.logger.debug("Unhandled market event %s for %s", event_type, self.name)

    # ------------------------------------------------------------------
    async def run_scan(
        self,
        *,
        reason: str = "manual",
        triggered_at: Any | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        if not self.active:
            self.logger.debug(
                "Ignoring scan request because strategy %s is inactive", self.name
            )
            return

        client = getattr(self, "ib_scanner_client", None)
        if client is None:
            message = "ib_scanner_client dependency is not configured"
            self.logger.error(message)
            await self._update_snapshot(
                {
                    "status": "error",
                    "last_error": message,
                    "trigger_reason": reason,
                    "last_run": self._normalise_timestamp(triggered_at),
                    "selections": [],
                    "metadata": metadata or {},
                }
            )
            return

        async with self._scan_lock:
            timestamp = self._normalise_timestamp(triggered_at)
            try:
                selections = await client.fetch_once(self.scanner_spec)
            except Exception as exc:  # pragma: no cover - defensive
                error_message = f"scanner fetch failed: {exc}"
                self.logger.exception(
                    "Failed to execute scanner fetch for %s: %s", self.name, exc
                )
                await self._update_snapshot(
                    {
                        "status": "error",
                        "last_error": error_message,
                        "trigger_reason": reason,
                        "last_run": timestamp,
                        "selections": [],
                        "metadata": metadata or {},
                    }
                )
                return

            limited = list(selections[: self.selection_limit])
            try:
                await self._sync_children(limited)
            except Exception as exc:  # pragma: no cover - defensive
                error_message = f"child sync failed: {exc}"
                self.logger.exception(
                    "Failed to sync child strategies for %s: %s", self.name, exc
                )
                await self._update_snapshot(
                    {
                        "status": "error",
                        "last_error": error_message,
                        "trigger_reason": reason,
                        "last_run": timestamp,
                        "selections": [selection.serialize() for selection in limited],
                        "metadata": metadata or {},
                    }
                )
                return

            await self._update_snapshot(
                {
                    "status": "ok",
                    "last_error": None,
                    "trigger_reason": reason,
                    "last_run": timestamp,
                    "metadata": metadata or {},
                    "selections": [selection.serialize() for selection in limited],
                    "total_candidates": len(selections),
                }
            )
            self.logger.info(
                "Scanner execution for %s yielded %s selections (limit %s)",
                self.name,
                len(limited),
                self.selection_limit,
            )

    # ------------------------------------------------------------------
    async def generate_orders(self) -> Sequence[Mapping[str, Any]]:
        return []

    # ------------------------------------------------------------------
    async def _sync_children(self, selections: Sequence[ScannerSelection]) -> None:
        controller = getattr(self, "child_controller", None)
        if controller is None:
            self.logger.debug(
                "No child controller configured for %s; skipping child sync",
                self.name,
            )
            return

        handler = getattr(controller, "sync_children", None)
        if handler is None:
            raise StrategyError("child_controller does not expose sync_children")

        args = (self, list(selections))
        try:
            result = handler(*args)
        except TypeError:
            result = handler(self, list(selections), metadata={})
        if inspect.isawaitable(result):
            await result

    # ------------------------------------------------------------------
    async def _handle_child_event(self, event: Mapping[str, Any]) -> None:
        state: MutableMapping[str, Any] = self._runtime_snapshot.setdefault(
            "scanner", {}
        )
        state["last_child_event"] = _sanitize_for_snapshot(event)
        state.setdefault("status", "running")
        state["last_updated"] = _now_iso()
        await self._publish_snapshot()

    # ------------------------------------------------------------------
    async def _update_snapshot(self, updates: Mapping[str, Any]) -> None:
        state: MutableMapping[str, Any] = self._runtime_snapshot.setdefault(
            "scanner", {}
        )
        for key, value in updates.items():
            state[key] = _sanitize_for_snapshot(value)
        state.setdefault("child_strategy_type", self.child_strategy_type)
        state.setdefault("max_children", self.max_children)
        state.setdefault("selection_limit", self.selection_limit)
        state["last_updated"] = _now_iso()
        await self._publish_snapshot()

    # ------------------------------------------------------------------
    async def _publish_snapshot(self) -> None:
        service = getattr(self, "performance_service", None)
        if service is None:
            return
        strategy_id = self._strategy_identifier()
        if strategy_id is None:
            return
        payload = deepcopy(self._runtime_snapshot)
        try:
            await service.publish_runtime_snapshot(strategy_id, payload)
        except Exception:  # pragma: no cover - defensive
            self.logger.exception(
                "Failed to publish runtime snapshot for %s", strategy_id
            )

    # ------------------------------------------------------------------
    async def _unregister_schedule(self) -> None:
        if not self._scheduler_registered:
            return
        scheduler = getattr(self, "scanner_scheduler", None)
        if scheduler is None:
            return
        strategy_id = self._strategy_identifier()
        try:
            await scheduler.unregister(strategy_id)
            self.logger.info(
                "Unregistered scanner schedule for %s", strategy_id
            )
        except Exception as exc:  # pragma: no cover - defensive
            self.logger.exception(
                "Failed to unregister scanner schedule for %s: %s",
                strategy_id,
                exc,
            )
        finally:
            self._scheduler_registered = False

    # ------------------------------------------------------------------
    async def _shutdown_children(self) -> None:
        controller = getattr(self, "child_controller", None)
        if controller is None:
            return

        candidates = (
            "shutdown_parent",
            "shutdown_children",
            "stop_children",
            "remove_parent",
        )
        for name in candidates:
            handler = getattr(controller, name, None)
            if handler is None:
                continue
            try:
                result = handler(self)
            except TypeError:
                result = handler(self._strategy_identifier())
            if inspect.isawaitable(result):
                try:
                    await result
                except Exception as exc:  # pragma: no cover - defensive
                    self.logger.exception(
                        "Child controller %s failed during shutdown for %s: %s",
                        name,
                        self.name,
                        exc,
                    )
            return

        # fallback: attempt an empty sync to prompt controller cleanup
        try:
            await self._sync_children([])
        except Exception as exc:  # pragma: no cover - defensive
            self.logger.debug(
                "Failed fallback child sync during shutdown for %s: %s",
                self.name,
                exc,
            )

    # ------------------------------------------------------------------
    def _extract_payload(self, event: Mapping[str, Any]) -> Mapping[str, Any]:
        payload = event.get("payload")
        if isinstance(payload, Mapping):
            return payload
        return event

    # ------------------------------------------------------------------
    def _normalise_timestamp(self, value: Any | None) -> str:
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            else:
                value = value.astimezone(timezone.utc)
            return value.isoformat()
        if isinstance(value, str) and value:
            return value
        return _now_iso()

    # ------------------------------------------------------------------
    def _strategy_identifier(self) -> StrategyIdentifier | None:
        identifier = normalize_strategy_identifier(self.identifier)
        if identifier is not None:
            return identifier
        return self.name
