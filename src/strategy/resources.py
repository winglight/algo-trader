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
from .repository import (
    StrategyRepository,
    StrategyRiskSettingsRecord,
    StrategyRiskSettingsRepository,
)
from .runner import StrategyRunner
from .base import BaseStrategy, StrategyManager, StrategyRegistrationError
from .templates import DomMomentumStrategy, MeanReversionStrategy
from .orders_client import AsyncOrdersClient, StrategyOrderExecutor

from ..app_logging.config import LoggingConfig
from ..redis_client.manager import RedisClientManager
from ..redis_client.pubsub import PubSubChannel
from ..common.market_data.bootstrap import MarketDataSubscriptionBootstrapper
from ..risk.strategy_manager import StrategyRiskConfig, StrategyRiskManager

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
    risk_manager: StrategyRiskManager | None = None
    orders_client: AsyncOrdersClient | None = None
    order_executor: StrategyOrderExecutor | None = None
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
        if self.risk_manager is None:
            self.risk_manager = StrategyRiskManager()
        self.shared_dependencies.setdefault("risk_manager", self.risk_manager)
        if self.repository is not None and self.risk_repository is None:
            self.risk_repository = StrategyRiskSettingsRepository(
                self.repository.session_factory
            )
        if (
            self.orders_client is None
            and settings is not None
            and settings.orders_service_base_url
        ):
            self.orders_client = AsyncOrdersClient(
                settings.orders_service_base_url,
                timeout=settings.orders_service_timeout,
            )
        if self.order_executor is None and self.orders_client is not None:
            metadata_provider = self._build_strategy_metadata
            position_provider = self.shared_dependencies.get("position_provider")
            if position_provider is not None and not callable(position_provider):
                position_provider = None
            risk_evaluator = self.shared_dependencies.get("risk_evaluator")
            evaluator_callable = (
                risk_evaluator if callable(risk_evaluator) else None
            )
            self.order_executor = StrategyOrderExecutor(
                self.orders_client,
                risk_manager=self.risk_manager,
                risk_evaluator=evaluator_callable,
                metadata_provider=metadata_provider,
                position_provider=position_provider,
            )
        if self.runner_factory is None:
            handler = (
                self.order_executor.handle_orders
                if self.order_executor is not None
                else self._default_order_handler
            )
            self.runner_factory = lambda manager: StrategyRunner(
                manager, order_handler=handler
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

    def _build_strategy_metadata(self, strategy: BaseStrategy) -> Mapping[str, Any]:
        metadata: dict[str, Any] = {}
        strategy_id = getattr(strategy, "name", None)
        if strategy_id:
            metadata["strategy_id"] = strategy_id
        description = getattr(strategy, "description", None)
        if description:
            metadata["strategy_name"] = description
        return metadata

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
        await self.refresh_risk_settings()
        return loaded

    async def refresh_risk_settings(self) -> None:
        if self.risk_repository is None or self.risk_manager is None:
            return
        records = await self.risk_repository.list()
        configs = [
            _record_to_risk_config(record)
            for record in records
            if record is not None
        ]
        self.risk_manager.configure_strategies(configs)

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


def _record_to_risk_config(record: StrategyRiskSettingsRecord) -> StrategyRiskConfig:
    max_position = (
        float(record.max_position)
        if record.max_position is not None
        else None
    )
    max_trade_quantity = max_position
    max_daily_loss = (
        float(record.loss_threshold)
        if record.loss_threshold is not None
        else None
    )
    stop_timeout = None
    if record.loss_duration_minutes is not None:
        try:
            stop_timeout = float(record.loss_duration_minutes) * 60.0
        except (TypeError, ValueError):  # pragma: no cover - defensive
            stop_timeout = None
    return StrategyRiskConfig(
        strategy_id=record.strategy_id,
        max_position=max_position,
        max_trade_quantity=max_trade_quantity,
        max_daily_loss=max_daily_loss,
        allow_add_ons=not record.forbid_pyramiding,
        stop_timeout=stop_timeout,
        stop_reason="strategy_risk_timeout",
    )
