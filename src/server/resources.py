"""Resource container used by the FastAPI application."""

from __future__ import annotations

from dataclasses import dataclass, field
from importlib.util import find_spec
from typing import TYPE_CHECKING, Callable, Mapping

from ati_shared_sdk.app_logging.config import LoggingConfig

from ati_shared_sdk.queue_manager.queue import TaskQueue

from ati_shared_sdk.redis_client.manager import RedisClientManager

if find_spec("ati_shared_sdk.shared.metrics") is not None:
    from ati_shared_sdk.shared.metrics import ObservabilityMetrics
from ati_shared_sdk.shared.metrics import ObservabilityMetrics

if TYPE_CHECKING:  # pragma: no cover - used for type hints only
    from .websocket import WebSocketHub
    from .notifications import NotificationManager
    from .notification_settings import NotificationDispatcher, NotificationSettingsManager
    from .services import ServiceController, ServiceHealthChecker, ServiceRegistry
    from .discovery import ServiceDiscovery, ServiceInstance
    from .market_data import (
        BackfillManager,
        MarketDataCatalog,
        MarketDataServiceClient,
    )
    from .market_subscriptions import MarketSubscriptionCoordinator
    from .market_stream import MarketSubscriptionStreamManager
    from .backfill_worker import MarketDataBackfillWorker
    from .account import AccountServiceClient
    from .orders import OrderServiceClient
    from .risk import RiskServiceClient

try:  # pragma: no cover - optional dependency
    from ati_shared_sdk.database.engine import AsyncEngine
except Exception:  # pragma: no cover - fallback for optional database module
    AsyncEngine = object  # type: ignore[assignment]


__all__ = ["AppResources"]


@dataclass(slots=True)
class AppResources:
    """Collection of shared resources injected into the FastAPI app."""

    logging_config: LoggingConfig | None = None
    redis_manager: RedisClientManager | None = None
    database_factory: Callable[[], AsyncEngine] | None = None
    queues: Mapping[str, TaskQueue] = field(default_factory=dict)
    metrics: ObservabilityMetrics | None = None
    websocket_hub: "WebSocketHub | None" = None
    notification_manager: "NotificationManager | None" = None
    notification_settings_manager: "NotificationSettingsManager | None" = None
    notification_dispatcher: "NotificationDispatcher | None" = None
    service_registry: "ServiceRegistry | None" = None
    service_health_checker: "ServiceHealthChecker | None" = None
    service_controller: "ServiceController | None" = None
    service_discovery: "ServiceDiscovery | None" = None
    discovered_services: "Mapping[str, ServiceInstance | None]" = field(
        default_factory=dict
    )
    service_discovery_snapshot: Mapping[str, object] = field(default_factory=dict)
    market_data_catalog: "MarketDataCatalog | None" = None
    backfill_manager: "BackfillManager | None" = None
    backfill_worker: "MarketDataBackfillWorker | None" = None
    account_client: "AccountServiceClient | None" = None
    orders_client: "OrderServiceClient | None" = None
    market_data_client: "MarketDataServiceClient | None" = None
    market_subscription_coordinator: "MarketSubscriptionCoordinator | None" = None
    market_stream_manager: "MarketSubscriptionStreamManager | None" = None
    risk_client: "RiskServiceClient | None" = None
