"""Dependency container for the Risk service."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

from ..app_logging.config import LoggingConfig
from ..redis_client.manager import RedisClientManager
from ..risk.engine import RiskEngine
from ..risk.repository import RiskRuleRepository
from ..common.market_data.bootstrap import MarketDataSubscriptionBootstrapper
from ..server.discovery import ServiceDiscovery
from ..shared import ServiceConfigResolver

if TYPE_CHECKING:  # pragma: no cover - for typing only
    from ..database.engine import AsyncEngine
    from ..redis_client.pubsub import PubSubChannel
    from ..strategy.orders_client import AsyncOrdersClient
    from .state import RiskStateStore
    from .subscribers import RiskDataMonitor

__all__ = ["RiskServiceResources"]


@dataclass(slots=True)
class RiskServiceResources:
    """Collection of optional dependencies for the Risk service application."""

    logging_config: LoggingConfig | None = None
    redis_manager: RedisClientManager | None = None
    engine: RiskEngine | None = None
    publisher: "PubSubChannel" | None = None
    database_factory: Callable[[], "AsyncEngine"] | None = None
    repository: RiskRuleRepository | None = None
    state_store: "RiskStateStore" | None = None
    monitor: "RiskDataMonitor" | None = None
    market_data_helper: MarketDataSubscriptionBootstrapper | None = None
    orders_client: "AsyncOrdersClient" | None = None
    service_discovery: ServiceDiscovery | None = None
    orders_config_resolver: ServiceConfigResolver | None = None
    market_data_config_resolver: ServiceConfigResolver | None = None
    account_config_resolver: ServiceConfigResolver | None = None
    global_runtime: object | None = None
