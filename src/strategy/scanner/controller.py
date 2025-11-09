"""Child strategy management for scanner orchestrated deployments."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from typing import Any, Callable, Mapping, Sequence

from ..base import BaseStrategy, StrategyError, StrategyManager, StrategyRegistrationError
from ..registry import StrategyConfigModel, StrategyRegistry
from ..runner import StrategyRunner
from ..types import StrategyIdentifier, normalize_strategy_identifier
from ...risk.strategy_manager import StrategyRiskManager
from .models import ScannerSelection
from .hierarchy import StrategyHierarchy

__all__ = ["ChildStrategyController"]


class ChildStrategyController:
    """Coordinate the lifecycle of child strategies spawned by scanner parents."""

    def __init__(
        self,
        *,
        strategy_manager: StrategyManager,
        strategy_registry: StrategyRegistry,
        strategy_runner: StrategyRunner | None = None,
        runner_factory: Callable[[StrategyManager], StrategyRunner] | None = None,
        scanner_scheduler: Any | None = None,
        max_children: int | None = None,
        scanner_defaults: Any | None = None,
        strategy_hierarchy: StrategyHierarchy | None = None,
        risk_manager: StrategyRiskManager | None = None,
        logger: logging.Logger | None = None,
        event_publisher: Any | None = None,
        monitor: Any | None = None,
    ) -> None:
        self._manager = strategy_manager
        self._registry = strategy_registry
        self._runner = strategy_runner
        self._runner_factory = runner_factory
        self._scheduler = scanner_scheduler
        self._hierarchy = strategy_hierarchy
        self._risk_manager = risk_manager
        self._logger = logger or logging.getLogger(__name__)
        self._event_publisher = event_publisher
        self._max_children = max_children
        if self._max_children is None and scanner_defaults is not None:
            self._max_children = getattr(scanner_defaults, "max_children", None)
        self._lock = asyncio.Lock()
        self._monitor = monitor

    # ------------------------------------------------------------------
    @property
    def logger(self) -> logging.Logger:
        return self._logger

    # ------------------------------------------------------------------
    def set_runner(self, runner: StrategyRunner) -> None:
        self._runner = runner

    # ------------------------------------------------------------------
    def set_event_publisher(self, publisher: Any | None) -> None:
        self._event_publisher = publisher

    # ------------------------------------------------------------------
    async def sync_children(
        self,
        parent: BaseStrategy,
        selections: Sequence[ScannerSelection],
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        """Ensure child strategies match ``selections`` for ``parent``."""

        async with self._lock:
            await self._synchronise_locked(parent, selections, metadata)

    # ------------------------------------------------------------------
    async def _synchronise_locked(
        self,
        parent: BaseStrategy,
        selections: Sequence[ScannerSelection],
        metadata: Mapping[str, Any] | None,
    ) -> None:
        parent_id = self._strategy_key(parent)
        parent_identifier = normalize_strategy_identifier(getattr(parent, "identifier", None))
        if parent_identifier is None:
            parent_identifier = parent_id
        if self._hierarchy is not None:
            self._hierarchy.register_parent(
                parent_id,
                metrics_owner_id=parent_identifier,
                metadata=dict(metadata or {}),
            )
        limit = self._determine_limit(parent)
        unique: dict[str, ScannerSelection] = {}
        ordered: list[ScannerSelection] = []
        for selection in selections:
            raw_symbol = selection.symbol
            symbol = raw_symbol.strip().upper()
            # Skip placeholders like UNKNOWN_* to avoid invalid subscriptions
            if not symbol or symbol.startswith("UNKNOWN_"):
                try:
                    payload = selection.serialize()
                except Exception:
                    payload = {"serialize_error": True}
                self._logger.warning(
                    "Skipping invalid scanner selection: symbol=%r reason=%s payload=%s",
                    raw_symbol,
                    "empty" if not symbol else "unknown_placeholder",
                    payload,
                )
                continue
            if symbol in unique:
                self._logger.debug("Duplicate symbol in scan results skipped: %s", symbol)
                continue
            unique[symbol] = selection
            ordered.append(selection)
            if limit is not None and len(ordered) >= limit:
                self._logger.debug(
                    "Selection limit reached (%s); remaining symbols will be ignored",
                    limit,
                )
                break
        desired_symbols = [selection.symbol.strip().upper() for selection in ordered]
        try:
            self._logger.info(
                "Scanner sync prepared: parent=%s total=%d valid=%d skipped=%d limit=%s",
                parent_id,
                len(selections),
                len(desired_symbols),
                len(selections) - len(desired_symbols),
                limit,
            )
        except Exception:
            # Defensive logging path; don't block sync on logger formatting errors
            self._logger.debug("Scanner sync summary logging failed", exc_info=True)
        await self._reconcile_children(parent, parent_id, desired_symbols, unique)
        await self._emit_children_event(parent, parent_id)

    # ------------------------------------------------------------------
    async def _reconcile_children(
        self,
        parent: BaseStrategy,
        parent_key: str,
        desired_symbols: Sequence[str],
        selection_map: Mapping[str, ScannerSelection],
    ) -> None:
        existing = self._existing_children(parent, parent_key)
        desired_ids = [self._child_slug(parent_key, symbol) for symbol in desired_symbols]
        to_remove = [child for child in existing if child not in desired_ids]
        for child_slug in to_remove:
            await self._shutdown_child(child_slug)
        for symbol in desired_symbols:
            selection = selection_map.get(symbol)
            child_slug = self._child_slug(parent_key, symbol)
            if child_slug in existing:
                await self._update_child(parent, child_slug, symbol, selection)
                continue
            await self._launch_child(parent, child_slug, symbol, selection)

    # ------------------------------------------------------------------
    def _existing_children(self, parent: BaseStrategy, parent_key: str) -> list[str]:
        existing: set[str] = set()
        if self._hierarchy is not None:
            existing.update(context.key for context in self._hierarchy.children_of(parent_key))
        for strategy in self._manager.iter_strategies():
            if strategy is parent:
                continue
            name = getattr(strategy, "name", None)
            if isinstance(name, str) and name.startswith(f"{parent_key}::"):
                existing.add(name)
        return sorted(existing)

    # ------------------------------------------------------------------
    async def _launch_child(
        self,
        parent: BaseStrategy,
        child_slug: str,
        symbol: str,
        selection: ScannerSelection | None,
    ) -> None:
        config = self._build_child_config(parent, child_slug, symbol, selection)
        try:
            strategy = self._registry.create_instance(config)
        except StrategyRegistrationError as exc:
            self.logger.warning("Failed to instantiate child strategy %s: %s", child_slug, exc)
            return
        strategy.identifier = child_slug
        setattr(strategy, "parent_strategy", getattr(parent, "name", None))
        owner_identifier = normalize_strategy_identifier(getattr(parent, "identifier", None))
        if owner_identifier is None:
            owner_identifier = self._strategy_key(parent)
        setattr(strategy, "metrics_owner_id", owner_identifier)
        setattr(strategy, "scanner_selection", selection.serialize() if selection else None)
        try:
            self._manager.register(strategy, auto_start=False)
        except StrategyRegistrationError:
            await self._update_child(parent, child_slug, symbol, selection)
            return
        self._apply_child_parameters(parent, strategy, symbol, selection)
        await self._start_child(child_slug)
        self._register_hierarchy_child(parent, child_slug, symbol, selection)
        self._clone_parent_risk(parent, child_slug)

    # ------------------------------------------------------------------
    async def _update_child(
        self,
        parent: BaseStrategy,
        child_slug: str,
        symbol: str,
        selection: ScannerSelection | None,
    ) -> None:
        try:
            strategy = self._manager.get(child_slug)
        except StrategyRegistrationError:
            await self._launch_child(parent, child_slug, symbol, selection)
            return
        owner_identifier = normalize_strategy_identifier(getattr(parent, "identifier", None))
        if owner_identifier is None:
            owner_identifier = self._strategy_key(parent)
        setattr(strategy, "metrics_owner_id", owner_identifier)
        setattr(strategy, "parent_strategy", getattr(parent, "name", None))
        self._apply_child_parameters(parent, strategy, symbol, selection)
        await self._start_child(child_slug)
        self._register_hierarchy_child(parent, child_slug, symbol, selection)
        self._clone_parent_risk(parent, child_slug)

    # ------------------------------------------------------------------
    def _apply_child_parameters(
        self,
        parent: BaseStrategy,
        strategy: BaseStrategy,
        symbol: str,
        selection: ScannerSelection | None,
    ) -> None:
        updates: dict[str, Any] = {}
        base_parameters = getattr(parent, "child_parameters", {})
        if isinstance(base_parameters, Mapping):
            for key, value in base_parameters.items():
                if not isinstance(key, str):
                    updates[key] = value
                    continue
                if self._should_replace_symbol_parameter(key, value):
                    updates[key] = symbol
                else:
                    updates[key] = value
        updates["symbol"] = symbol
        selection_payload = selection.serialize() if selection else None
        if selection_payload is not None:
            updates["scanner_selection"] = selection_payload
        try:
            strategy.apply_parameter_updates(updates)
        except Exception:  # pragma: no cover - defensive logging
            self.logger.debug("Failed to apply parameter updates to %s", strategy.name, exc_info=True)
        if hasattr(strategy, "symbol"):
            setattr(strategy, "symbol", symbol)
        if selection_payload is not None:
            setattr(strategy, "scanner_selection", selection_payload)

    # ------------------------------------------------------------------
    def _should_replace_symbol_parameter(self, key: str, value: Any) -> bool:
        """Return ``True`` when child parameters should inherit ``symbol``."""

        normalised_key = key.strip().lower()
        symbol_keys = {
            "symbol",
            "primary_symbol",
            "ticker",
            "subscribe_id",
            "subscription_id",
        }
        if normalised_key in symbol_keys:
            return True
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return False
            if text == "{symbol}" or text.lower() == "{symbol}":
                return True
            if text.startswith("{") and text.endswith("}"):
                inner = text[1:-1].strip().lower()
                if "symbol" in inner:
                    return True
        return False

    # ------------------------------------------------------------------
    def _build_child_config(
        self,
        parent: BaseStrategy,
        child_slug: str,
        symbol: str,
        selection: ScannerSelection | None,
    ) -> StrategyConfigModel:
        parameters: dict[str, Any] = {}
        base_parameters = getattr(parent, "child_parameters", {})
        if isinstance(base_parameters, Mapping):
            parameters.update(base_parameters)
        parameters.setdefault("symbol", symbol)
        if selection is not None:
            parameters.setdefault("scanner_selection", selection.serialize())
        title = child_slug
        description = f"{getattr(parent, 'description', parent.name)} :: {symbol}"
        config = StrategyConfigModel(
            strategy_type=getattr(parent, "child_strategy_type", ""),
            title=title,
            description=description,
            enabled=True,
            parameters=parameters,
            primary_symbol=symbol,
            strategy_origin=f"scanner:{parent.name}",
        )
        return config

    # ------------------------------------------------------------------
    def _determine_limit(self, parent: BaseStrategy) -> int | None:
        limit = getattr(parent, "selection_limit", None)
        max_children = getattr(parent, "max_children", None)
        candidates = [limit, max_children, self._max_children]
        numeric = [int(value) for value in candidates if isinstance(value, int) and value > 0]
        if not numeric:
            return None
        return min(numeric)

    # ------------------------------------------------------------------
    def _strategy_key(self, strategy: BaseStrategy) -> str:
        identifier = normalize_strategy_identifier(getattr(strategy, "identifier", None))
        if identifier is None:
            name = getattr(strategy, "name", None)
            if isinstance(name, str) and name:
                return name
            raise StrategyError("Parent strategy must expose a name or identifier")
        return str(identifier)

    # ------------------------------------------------------------------
    def _child_slug(self, parent_key: str, symbol: str) -> str:
        return f"{parent_key}::{symbol.strip().upper()}"

    # ------------------------------------------------------------------
    async def _start_child(self, child_slug: str) -> None:
        runner = await self._ensure_runner()
        if runner is None:
            return
        try:
            await runner.start_strategy(child_slug, ignore_schedule=True)
        except StrategyError as exc:
            self.logger.warning("Failed to start child strategy %s: %s", child_slug, exc)

    # ------------------------------------------------------------------
    async def _ensure_runner(self) -> StrategyRunner | None:
        if self._runner is not None:
            return self._runner
        if self._runner_factory is None:
            return None
        try:
            runner = self._runner_factory(self._manager)
        except Exception:  # pragma: no cover - defensive logging
            self.logger.exception("Child strategy controller failed to create strategy runner")
            return None
        self._runner = runner
        return runner

    # ------------------------------------------------------------------
    async def _shutdown_child(self, child_slug: str) -> None:
        runner = await self._ensure_runner()
        start = time.perf_counter()
        success = True
        failure_reason: str | None = None
        if runner is not None:
            try:
                await runner.stop_strategy(child_slug)
            except StrategyError:
                success = False
                failure_reason = "runner_stop_error"
        try:
            self._manager.unregister(child_slug)
        except StrategyRegistrationError:
            success = False
            failure_reason = failure_reason or "unregister_failed"
        if self._hierarchy is not None:
            self._hierarchy.remove_child(child_slug)
        if self._risk_manager is not None:
            self._risk_manager.unregister_strategy(child_slug)
        monitor = self._monitor
        if monitor is not None:
            duration = time.perf_counter() - start
            try:
                monitor.record_child_reclaim(
                    child_slug,
                    duration=duration,
                    success=success,
                    reason=failure_reason,
                )
            except Exception:  # pragma: no cover - defensive metrics path
                self._logger.debug("Failed to record child reclamation metrics", exc_info=True)

    # ------------------------------------------------------------------
    def _register_hierarchy_child(
        self,
        parent: BaseStrategy,
        child_slug: str,
        symbol: str,
        selection: ScannerSelection | None,
    ) -> None:
        if self._hierarchy is None:
            return
        metadata: dict[str, Any] = {}
        if selection is not None:
            metadata.update(selection.serialize())
        metadata.setdefault("parent", getattr(parent, "name", None))
        metadata.setdefault("strategy_type", getattr(parent, "child_strategy_type", None))
        parent_key = self._strategy_key(parent)
        self._hierarchy.map_child(parent_key, child_slug, symbol=symbol, metadata=metadata)

    # ------------------------------------------------------------------
    def _clone_parent_risk(self, parent: BaseStrategy, child_slug: str) -> None:
        if self._risk_manager is None:
            return
        parent_identifier = getattr(parent, "identifier", None)
        child_identifier: StrategyIdentifier = child_slug
        try:
            self._risk_manager.inherit_strategy(
                child_identifier,
                parent_identifier or parent.name,
            )
        except Exception:  # pragma: no cover - defensive logging
            self.logger.debug(
                "Failed to clone risk configuration for child %s", child_slug, exc_info=True
            )

    # ------------------------------------------------------------------
    async def _emit_children_event(
        self, parent: BaseStrategy, parent_key: str
    ) -> None:
        publisher = self._event_publisher
        hierarchy = self._hierarchy
        if publisher is None or hierarchy is None:
            return
        handler = getattr(publisher, "publish_children", None)
        if handler is None:
            return
        contexts = hierarchy.children_of(parent_key)
        parent_payload = self._parent_payload(parent, parent_key)
        try:
            result = handler(parent_payload, contexts)
        except TypeError:
            result = handler(parent_payload, list(contexts))
        except Exception:  # pragma: no cover - defensive logging
            self.logger.exception(
                "Failed to publish children event for %s", parent_key
            )
            return
        if inspect.isawaitable(result):
            try:
                await result
            except Exception:  # pragma: no cover - defensive logging
                self.logger.exception(
                    "Children event publisher errored for %s", parent_key
                )

    # ------------------------------------------------------------------
    def _parent_payload(self, parent: BaseStrategy, parent_key: str) -> dict[str, Any]:
        identifier = normalize_strategy_identifier(getattr(parent, "identifier", None))
        payload: dict[str, Any] = {
            "id": identifier or parent_key,
            "key": parent_key,
            "name": getattr(parent, "name", None),
            "title": getattr(parent, "title", None),
            "strategy_type": getattr(parent, "strategy_type", None),
        }
        description = getattr(parent, "description", None)
        if isinstance(description, str) and description.strip():
            payload["description"] = description
        return {key: value for key, value in payload.items() if value is not None}

