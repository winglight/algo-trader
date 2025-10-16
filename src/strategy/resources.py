"""Resource container for the strategy service."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, TYPE_CHECKING

from .discovery import discover_strategy_templates
from .metrics import (
    FillEvent,
    InMemoryMetricsStore,
    StrategyMetricsScheduler,
    StrategyPerformanceService,
)
from .runtime import DomRuntimeTelemetryService
from .dom_service import RedisDomService
from .registry import StrategyRegistry
from .repository import StrategyRepository, StrategyRiskSettingsRepository
from .runner import StrategyRunner
from .base import StrategyManager, StrategyRegistrationError
from .templates import DomMomentumStrategy, MeanReversionStrategy

from ..app_logging.config import LoggingConfig
from ..redis_client.manager import RedisClientManager
from ..redis_client.pubsub import PubSubChannel
from ..common.market_data.bootstrap import MarketDataSubscriptionBootstrapper

__all__ = ["StrategyServiceResources"]


LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:  # pragma: no cover - import only for typing
    from src.strategy_service.config import StrategyServiceSettings


@dataclass(slots=True)
class StrategyServiceResources:
    """Collection of components required by the strategy service."""

    manager: StrategyManager = field(default_factory=StrategyManager)
    registry: StrategyRegistry = field(default_factory=StrategyRegistry)
    performance_service: StrategyPerformanceService | None = None
    metrics_scheduler: StrategyMetricsScheduler | None = None
    runner_factory: Callable[[StrategyManager], StrategyRunner] | None = None
    shared_dependencies: dict[str, Any] = field(default_factory=dict)
    repository: StrategyRepository | None = None
    risk_repository: StrategyRiskSettingsRepository | None = None
    redis_manager: RedisClientManager | None = None
    pubsub_channel: PubSubChannel | None = None
    logging_config: LoggingConfig | None = None
    runtime_telemetry: DomRuntimeTelemetryService | None = None
    market_data_bootstrapper: MarketDataSubscriptionBootstrapper | None = None
    dom_service: RedisDomService | None = None
    _settings: "StrategyServiceSettings | None" = field(
        default=None, init=False, repr=False
    )

    def initialise(self, settings: "StrategyServiceSettings | None" = None) -> None:
        if settings is not None:
            self._settings = settings
        elif self._settings is None:
            from src.strategy_service.config import StrategyServiceSettings

            self._settings = StrategyServiceSettings()

        if settings is not None:
            channel_dependencies: dict[str, Any] = {}
            if settings.market_data_channel_prefix:
                channel_dependencies["redis_channel_prefix"] = (
                    settings.market_data_channel_prefix
                )
            if settings.market_data_dom_channel:
                channel_dependencies["dom_channel"] = settings.market_data_dom_channel
            if settings.market_data_ticker_channel:
                channel_dependencies["ticker_channel"] = (
                    settings.market_data_ticker_channel
                )
            if settings.market_data_bar_channel:
                channel_dependencies["bar_channel"] = settings.market_data_bar_channel
            channel_dependencies.setdefault(
                "dom_throttle_seconds", settings.market_data_dom_throttle_seconds
            )
            for key, value in channel_dependencies.items():
                self.shared_dependencies.setdefault(key, value)
        if self.market_data_bootstrapper is not None:
            self.shared_dependencies.setdefault(
                "market_data_bootstrapper", self.market_data_bootstrapper
            )

        if self.performance_service is None:
            store = InMemoryMetricsStore()
            self.performance_service = StrategyPerformanceService(store)
        if self.metrics_scheduler is None:
            self.metrics_scheduler = StrategyMetricsScheduler(self.performance_service)
        if self.runtime_telemetry is None:
            self.runtime_telemetry = DomRuntimeTelemetryService()
        self.shared_dependencies.setdefault("runtime_telemetry", self.runtime_telemetry)
        if self.repository is not None and self.risk_repository is None:
            self.risk_repository = StrategyRiskSettingsRepository(
                self.repository.session_factory
            )
        if self.runner_factory is None:
            self.runner_factory = lambda manager: StrategyRunner(
                manager, order_handler=self._default_order_handler
            )
        for template in (DomMomentumStrategy, MeanReversionStrategy):
            try:
                self.registry.register(template)
            except StrategyRegistrationError:  # pragma: no cover - already registered
                continue
        self.refresh_templates()
        self._ensure_dom_service()
        if self.shared_dependencies:
            self.manager.set_shared_dependencies(**self.shared_dependencies)

    def create_runner(self) -> StrategyRunner:
        if self.runner_factory is None:
            self.initialise(self._settings)
            assert self.runner_factory is not None
        runner = self.runner_factory(self.manager)
        self.shared_dependencies["event_dispatcher"] = runner.dispatch_market_event
        self.manager.set_shared_dependencies(**self.shared_dependencies)
        return runner

    def set_market_data_dependencies(
        self,
        *,
        pubsub: Any | None = None,
        candle_history_loader: Callable[[str, str, int], Any] | None = None,
        bootstrapper: MarketDataSubscriptionBootstrapper | None = None,
    ) -> None:
        updates: dict[str, Any] = {}
        if pubsub is not None:
            updates["pubsub"] = pubsub
            self.pubsub_channel = pubsub
        if candle_history_loader is not None:
            updates["candle_history_loader"] = candle_history_loader
        if bootstrapper is not None:
            updates["market_data_bootstrapper"] = bootstrapper
            self.market_data_bootstrapper = bootstrapper
        if not updates:
            return
        self.shared_dependencies.update(updates)
        self._ensure_dom_service()
        self.manager.set_shared_dependencies(**self.shared_dependencies)

    async def load_persisted_strategies(self) -> list[str]:
        """Load strategy configurations from the repository and register them."""

        if self.repository is None:
            return []

        loaded: list[str] = []
        records = await self.repository.list()
        for record in records:
            config = record.to_config()
            try:
                strategy = self.registry.create_instance(config)
            except StrategyRegistrationError:
                continue
            try:
                self.manager.register(strategy, auto_start=False)
            except StrategyRegistrationError:
                continue
            loaded.append(strategy.name)
        return loaded

    def refresh_templates(self) -> None:
        """Discover and register strategy templates from the configured package."""

        settings = self._settings
        if settings is None:
            from src.strategy_service.config import StrategyServiceSettings

            settings = StrategyServiceSettings()
            self._settings = settings

        package = getattr(settings, "strategy_package", "src.strategies")
        for template in discover_strategy_templates(package):
            try:
                self.registry.register(template)
            except StrategyRegistrationError:
                continue
            except Exception as exc:  # pragma: no cover - defensive logging
                LOGGER.exception("Failed to register strategy template %s: %s", template, exc)

    async def _default_order_handler(
        self, strategy, orders: list[Mapping[str, Any]]
    ) -> None:
        if self.performance_service is None:
            return

        timestamp = datetime.now(timezone.utc)
        for index, order in enumerate(orders):
            try:
                quantity = float(order.get("quantity", 0.0))
            except (TypeError, ValueError):
                continue
            if quantity == 0:
                continue

            side = str(order.get("side", "BUY")) or "BUY"
            price_raw = order.get("price") or order.get("last_price")
            try:
                price = float(price_raw) if price_raw is not None else 0.0
            except (TypeError, ValueError):
                price = 0.0

            pnl_raw = order.get("pnl")
            try:
                pnl = float(pnl_raw) if pnl_raw is not None else 0.0
            except (TypeError, ValueError):
                pnl = 0.0

            metadata = {
                key: value
                for key, value in order.items()
                if key not in {"side", "quantity", "price", "pnl"}
            }

            fill = FillEvent(
                strategy_id=strategy.name,
                timestamp=timestamp,
                quantity=quantity,
                price=price,
                side=side.upper(),
                pnl=pnl,
                metadata=metadata or None,
            )
            await self.performance_service.update_on_fill(strategy.name, fill)

    def _ensure_dom_service(self) -> None:
        if self.dom_service is not None:
            if self.market_data_bootstrapper is not None:
                self.dom_service.set_bootstrapper(self.market_data_bootstrapper)
            return
        pubsub = self.shared_dependencies.get("pubsub")
        if pubsub is None:
            return
        settings = self._settings
        dom_channel = self.shared_dependencies.get("dom_channel")
        if dom_channel is None and settings is not None:
            dom_channel = settings.market_data_dom_channel
        if dom_channel is None:
            dom_channel = "market.dom"
        prefix = self.shared_dependencies.get("redis_channel_prefix", "")
        dom_throttle = self.shared_dependencies.get("dom_throttle_seconds")
        if dom_throttle is None and settings is not None:
            dom_throttle = settings.market_data_dom_throttle_seconds
        service = RedisDomService(
            pubsub,
            channel=str(dom_channel),
            channel_prefix=str(prefix or ""),
            bootstrapper=self.market_data_bootstrapper,
            owner_id="strategy-service-dom",
            dom_throttle=dom_throttle if dom_throttle is not None else None,
        )
        self.dom_service = service
        self.shared_dependencies["dom_service"] = service
