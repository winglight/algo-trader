"""Resource container for the strategy service."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Mapping

from .metrics import (
    FillEvent,
    InMemoryMetricsStore,
    StrategyMetricsScheduler,
    StrategyPerformanceService,
)
from .registry import StrategyRegistry
from .repository import StrategyRepository
from .runner import StrategyRunner
from .base import StrategyManager, StrategyRegistrationError
from .templates import DomMomentumStrategy, MeanReversionStrategy

__all__ = ["StrategyServiceResources"]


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

    def initialise(self) -> None:
        if self.performance_service is None:
            store = InMemoryMetricsStore()
            self.performance_service = StrategyPerformanceService(store)
        if self.metrics_scheduler is None:
            self.metrics_scheduler = StrategyMetricsScheduler(self.performance_service)
        if self.runner_factory is None:
            self.runner_factory = lambda manager: StrategyRunner(
                manager, order_handler=self._default_order_handler
            )
        for template in (DomMomentumStrategy, MeanReversionStrategy):
            try:
                self.registry.register(template)
            except StrategyRegistrationError:  # pragma: no cover - already registered
                continue
        if self.shared_dependencies:
            self.manager.set_shared_dependencies(**self.shared_dependencies)

    def create_runner(self) -> StrategyRunner:
        if self.runner_factory is None:
            self.initialise()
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
    ) -> None:
        updates: dict[str, Any] = {}
        if pubsub is not None:
            updates["pubsub"] = pubsub
        if candle_history_loader is not None:
            updates["candle_history_loader"] = candle_history_loader
        if not updates:
            return
        self.shared_dependencies.update(updates)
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

    async def _default_order_handler(
        self, strategy, orders: list[Mapping[str, Any]]
    ) -> None:
        if self.performance_service is None:
            return

        timestamp = datetime.utcnow()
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
