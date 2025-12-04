"""High-level DOM service orchestration."""
from __future__ import annotations

import asyncio
import copy
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable, Dict, Iterable, Mapping, Optional, Protocol

LOGGER = logging.getLogger(__name__)


def _default_base_thresholds() -> Dict[str, Dict[str, float]]:
    from .tuner import DEFAULT_BASE_THRESHOLDS  # Avoid circular import at module load time.

    return copy.deepcopy(DEFAULT_BASE_THRESHOLDS)


def _default_feature_thresholds() -> Dict[str, Dict[str, float]]:
    from .tuner import DEFAULT_FEATURE_THRESHOLDS  # Avoid circular import at module load time.

    return copy.deepcopy(DEFAULT_FEATURE_THRESHOLDS)


@dataclass(frozen=True)
class DomLevel:
    """A single depth level."""

    price: Decimal
    size: Decimal


@dataclass(frozen=True)
class DomSnapshot:
    """Represents the latest consolidated DOM snapshot for a symbol."""

    symbol: str
    bids: tuple[DomLevel, ...]
    asks: tuple[DomLevel, ...]
    received_at: datetime
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DomDepthUpdate:
    """Payload received from the depth subscriber."""

    symbol: str
    bids: tuple[DomLevel, ...]
    asks: tuple[DomLevel, ...]
    received_at: datetime
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DomSymbolConfig:
    """Configuration for a tracked DOM symbol."""

    symbol: str
    depth_levels: int = 10
    metadata: Dict[str, Any] = field(default_factory=dict)


class DepthSubscriber(Protocol):
    """Protocol for market depth subscriptions."""

    async def subscribe(
        self,
        symbol: str,
        callback: Callable[[DomDepthUpdate], Awaitable[None]],
    ) -> None:
        """Start streaming depth updates for *symbol* to *callback*."""

    async def unsubscribe(self, symbol: str) -> None:
        """Stop streaming depth updates for *symbol*."""


class DomCache(Protocol):
    """Protocol for cache components that consolidate DOM updates."""

    def apply_update(self, update: DomDepthUpdate) -> Optional[DomSnapshot]:
        """Apply *update* and return a consolidated snapshot when available."""

    async def flush(self) -> None:
        """Persist pending cache state."""


class DomStatsAggregator(Protocol):
    """Protocol for statistics aggregators."""

    def process_snapshot(self, snapshot: DomSnapshot) -> Awaitable[None] | None:
        """Process a new DOM snapshot."""


class DomParameterTuner(Protocol):
    """Protocol for adaptive tuning components."""

    def observe_snapshot(self, snapshot: DomSnapshot) -> Awaitable[None] | None:
        """Adjust parameters based on *snapshot*."""


class DomSignalTracker(Protocol):
    """Protocol for tracking realised DOM signal outcomes."""

    def track_snapshot(self, snapshot: DomSnapshot) -> Awaitable[None] | None:
        """Track potential signal outcomes for *snapshot*."""


@dataclass
class _DomSubscription:
    config: DomSymbolConfig
    callback: Callable[[DomDepthUpdate], Awaitable[None]]
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class DomService:
    """Coordinates DOM subscriptions, caching, statistics, and adaptive tuning."""

    def __init__(
        self,
        *,
        depth_subscriber: DepthSubscriber,
        cache: DomCache,
        stats_aggregator: DomStatsAggregator | None = None,
        parameter_tuner: DomParameterTuner | None = None,
        signal_tracker: DomSignalTracker | None = None,
    ) -> None:
        self._depth_subscriber = depth_subscriber
        self._cache = cache
        self._stats_aggregator = stats_aggregator
        self._parameter_tuner = parameter_tuner
        self._signal_tracker = signal_tracker
        self._subscriptions: Dict[str, _DomSubscription] = {}
        self._lock = asyncio.Lock()
        self._running = False
        self._tuner_base_thresholds: Dict[str, Dict[str, float]] | None = None
        self._tuner_feature_thresholds: Dict[str, Dict[str, float]] | None = None
        self._trend_thresholds: list[float] | None = None
        self._listeners: set[
            Callable[[DomSnapshot], Awaitable[None] | None]
        ] = set()

    async def start(self) -> None:
        """Mark the service as running."""

        if self._running:
            LOGGER.debug("DomService already running")
            return
        self._running = True
        LOGGER.info("DomService started")

    async def stop(self) -> None:
        """Stop all subscriptions and flush outstanding cache state."""

        if not self._running:
            LOGGER.debug("DomService already stopped")
            return
        async with self._lock:
            tasks = [self._depth_subscriber.unsubscribe(symbol) for symbol in list(self._subscriptions)]
            self._subscriptions.clear()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self._cache.flush()
        self._running = False
        LOGGER.info("DomService stopped")

    async def start_symbol(self, config: DomSymbolConfig) -> None:
        """Begin streaming depth data for *config.symbol*."""

        if not self._running:
            raise RuntimeError("DomService must be started before starting a symbol")
        async with self._lock:
            if config.symbol in self._subscriptions:
                current = self._subscriptions[config.symbol]
                await self._depth_subscriber.subscribe(
                    config.symbol,
                    current.callback,
                    depth_levels=config.depth_levels,
                    force_restart=True,
                    metadata=config.metadata,
                )
                self._subscriptions[config.symbol] = _DomSubscription(config=config, callback=current.callback)
                LOGGER.info("Restarted DOM subscription for %s", config.symbol)
            else:
                callback = self._wrap_callback(config.symbol)
                await self._depth_subscriber.subscribe(
                    config.symbol,
                    callback,
                    depth_levels=config.depth_levels,
                    metadata=config.metadata,
                )
                self._subscriptions[config.symbol] = _DomSubscription(config=config, callback=callback)
                LOGGER.info("Started DOM subscription for %s", config.symbol)

    async def stop_symbol(self, symbol: str) -> None:
        """Stop streaming depth data for *symbol*."""

        async with self._lock:
            if symbol not in self._subscriptions:
                LOGGER.debug("Symbol %s not subscribed", symbol)
                return
            await self._depth_subscriber.unsubscribe(symbol)
            self._subscriptions.pop(symbol, None)
            LOGGER.info("Stopped DOM subscription for %s", symbol)

    def is_running(self) -> bool:
        """Return whether the service is marked as running."""

        return self._running

    def active_symbols(self) -> tuple[str, ...]:
        """Return the currently subscribed symbols."""

        return tuple(self._subscriptions.keys())

    def _wrap_callback(self, symbol: str) -> Callable[[DomDepthUpdate], Awaitable[None]]:
        async def _callback(update: DomDepthUpdate) -> None:
            if update.symbol != symbol:
                LOGGER.debug("Ignoring update for %s on subscription %s", update.symbol, symbol)
                return
            snapshot = self._cache.apply_update(update)
            if snapshot is None:
                return
            await self._dispatch_snapshot(snapshot)

        return _callback

    async def _dispatch_snapshot(self, snapshot: DomSnapshot) -> None:
        await asyncio.gather(
            self._maybe_call(self._stats_aggregator, "process_snapshot", snapshot),
            self._maybe_call(self._parameter_tuner, "observe_snapshot", snapshot),
            self._maybe_call(self._signal_tracker, "track_snapshot", snapshot),
            self._notify_listeners(snapshot),
            return_exceptions=True,
        )

    async def _maybe_call(self, component: Any, method: str, snapshot: DomSnapshot) -> None:
        if component is None:
            return
        func = getattr(component, method, None)
        if func is None:
            return
        result = func(snapshot)
        if asyncio.iscoroutine(result):
            await result

    # ------------------------------------------------------------------
    def register_listener(
        self, listener: Callable[[DomSnapshot], Awaitable[None] | None]
    ) -> Callable[[], None]:
        """Register a callback invoked for every consolidated snapshot."""

        if not callable(listener):
            raise TypeError("listener must be callable")
        self._listeners.add(listener)

        def _remove() -> None:
            self._listeners.discard(listener)

        return _remove

    # ------------------------------------------------------------------
    def remove_listener(
        self, listener: Callable[[DomSnapshot], Awaitable[None] | None]
    ) -> None:
        """Remove a previously registered listener."""

        self._listeners.discard(listener)

    # ------------------------------------------------------------------
    async def _notify_listeners(self, snapshot: DomSnapshot) -> None:
        if not self._listeners:
            return
        tasks: list[Awaitable[None]] = []
        for listener in tuple(self._listeners):
            try:
                result = listener(snapshot)
            except Exception:  # pragma: no cover - defensive logging
                LOGGER.exception("DOM listener callback failed")
                continue
            if asyncio.iscoroutine(result):
                tasks.append(result)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------------
    def get_tuner_base_thresholds(self) -> Dict[str, Dict[str, float]]:
        if self._tuner_base_thresholds is not None:
            return copy.deepcopy(self._tuner_base_thresholds)
        tuner = self._parameter_tuner
        if tuner is not None:
            base = getattr(tuner, "base_thresholds", None)
            if isinstance(base, Mapping):
                return self._copy_thresholds(base)
        return _default_base_thresholds()

    # ------------------------------------------------------------------
    def get_tuner_feature_thresholds(self) -> Dict[str, Dict[str, float]]:
        if self._tuner_feature_thresholds is not None:
            return copy.deepcopy(self._tuner_feature_thresholds)
        tuner = self._parameter_tuner
        if tuner is not None:
            feature_thresholds = getattr(tuner, "feature_thresholds", None)
            if isinstance(feature_thresholds, Mapping):
                return self._copy_thresholds(feature_thresholds)
        return _default_feature_thresholds()

    # ------------------------------------------------------------------
    def sanitize_feature_thresholds(
        self, thresholds: Mapping[str, Mapping[str, Any]] | None
    ) -> Dict[str, Dict[str, float]]:
        base = self._copy_thresholds(_default_feature_thresholds())
        if thresholds is None:
            return base
        for group, values in thresholds.items():
            if not isinstance(values, Mapping):
                continue
            target = base.setdefault(group, {})
            for key, value in values.items():
                try:
                    target[key] = float(value)
                except (TypeError, ValueError):
                    continue
        return base

    # ------------------------------------------------------------------
    def sanitize_trend_thresholds(
        self, thresholds: Iterable[Any] | None
    ) -> list[float] | None:
        if thresholds is None:
            return None
        cleaned: list[float] = []
        for value in thresholds:
            try:
                cleaned.append(float(value))
            except (TypeError, ValueError):
                continue
        return cleaned or None

    # ------------------------------------------------------------------
    def apply_tuner_base_thresholds(
        self,
        base_thresholds: Mapping[str, Mapping[str, Any]],
        *,
        feature_thresholds: Mapping[str, Mapping[str, Any]] | None = None,
        persist: bool = False,
        trend_thresholds: Iterable[Any] | None = None,
    ) -> Dict[str, Dict[str, float]]:
        sanitized_base = self._sanitize_base_thresholds(base_thresholds)
        sanitized_features = (
            self.sanitize_feature_thresholds(feature_thresholds)
            if feature_thresholds is not None
            else self.get_tuner_feature_thresholds()
        )
        trend_values = self.sanitize_trend_thresholds(trend_thresholds)

        self._tuner_base_thresholds = sanitized_base
        self._tuner_feature_thresholds = sanitized_features
        self._trend_thresholds = trend_values

        tuner = self._parameter_tuner
        if tuner is not None:
            base_attr = getattr(tuner, "base_thresholds", None)
            if isinstance(base_attr, dict):
                tuner.base_thresholds = self._copy_thresholds(sanitized_base)  # type: ignore[assignment]
            feature_attr = getattr(tuner, "feature_thresholds", None)
            if isinstance(feature_attr, dict):
                tuner.feature_thresholds = self._copy_thresholds(sanitized_features)  # type: ignore[assignment]

        LOGGER.info(
            "Applied DOM parameter tuner thresholds | persist=%s", persist
        )
        return copy.deepcopy(sanitized_base)

    # ------------------------------------------------------------------
    def _sanitize_base_thresholds(
        self, thresholds: Mapping[str, Mapping[str, Any]] | None
    ) -> Dict[str, Dict[str, float]]:
        base = self._copy_thresholds(_default_base_thresholds())
        if thresholds is None:
            return base
        for group, values in thresholds.items():
            if not isinstance(values, Mapping):
                continue
            target = base.setdefault(group, {})
            for key, value in values.items():
                try:
                    target[key] = float(value)
                except (TypeError, ValueError):
                    continue
        return base

    # ------------------------------------------------------------------
    def _copy_thresholds(
        self, source: Mapping[str, Mapping[str, Any]]
    ) -> Dict[str, Dict[str, float]]:
        copied: Dict[str, Dict[str, float]] = {}
        for group, values in source.items():
            if not isinstance(values, Mapping):
                continue
            copied[group] = {}
            for key, value in values.items():
                try:
                    copied[group][key] = float(value)
                except (TypeError, ValueError):
                    continue
        return copied
