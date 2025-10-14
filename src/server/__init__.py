"""FastAPI application factory and configuration exports."""

# Ensure anyio compatibility shims are initialised before public imports.
from . import anyio_compat as _anyio_compat  # noqa: F401

from .application import create_app
from .config import (
    AppSettings,
    ManagedServiceConfig,
    ServiceDocConfig,
    WebSocketChannelMapping,
    load_app_settings,
)
from .resources import AppResources
from .discovery import RedisServiceDiscovery, ServiceDiscovery, ServiceDiscoveryError
from .services import (
    RestartError,
    RestartResult,
    ServiceController,
    ServiceDefinition,
    ServiceHealthChecker,
    ServiceRegistry,
    ServiceStatus,
)
from .websocket import WebSocketHub
from .notifications import NotificationManager
from .market_data import (
    BackfillManager,
    BackfillJob,
    MarketDataCatalog,
    MarketDataServiceClient,
)
from .market_stream import MarketSubscriptionStreamManager
from .market_subscriptions import MarketSubscriptionCoordinator
from .backfill_worker import MarketDataBackfillWorker
from .risk import RiskServiceClient
from .strategy import StrategyServiceClient

__all__ = [
    "create_app",
    "AppSettings",
    "ManagedServiceConfig",
    "ServiceDocConfig",
    "WebSocketChannelMapping",
    "load_app_settings",
    "AppResources",
    "RedisServiceDiscovery",
    "ServiceDiscovery",
    "ServiceDiscoveryError",
    "ServiceRegistry",
    "ServiceDefinition",
    "ServiceHealthChecker",
    "ServiceController",
    "ServiceStatus",
    "RestartResult",
    "RestartError",
    "WebSocketHub",
    "NotificationManager",
    "MarketDataCatalog",
    "BackfillManager",
    "BackfillJob",
    "MarketDataServiceClient",
    "MarketSubscriptionCoordinator",
    "MarketSubscriptionStreamManager",
    "MarketDataBackfillWorker",
    "RiskServiceClient",
    "StrategyServiceClient",
]
