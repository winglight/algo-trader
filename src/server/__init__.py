"""FastAPI application factory and configuration exports."""

from .application import create_app
from .config import AppSettings, ManagedServiceConfig, ServiceDocConfig, load_app_settings
from .resources import AppResources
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
from .market_data import BackfillManager, BackfillJob, MarketDataCatalog

__all__ = [
    "create_app",
    "AppSettings",
    "ManagedServiceConfig",
    "ServiceDocConfig",
    "load_app_settings",
    "AppResources",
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
]
