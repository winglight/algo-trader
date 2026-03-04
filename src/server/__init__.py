"""FastAPI application factory and configuration exports."""

from importlib import import_module
from typing import Any

from . import anyio_compat as _anyio_compat

_ = _anyio_compat

_EXPORTS = {
    "create_app": "src.server.application",
    "AppSettings": "src.server.config",
    "ManagedServiceConfig": "src.server.config",
    "ServiceDocConfig": "src.server.config",
    "WebSocketChannelMapping": "src.server.config",
    "load_app_settings": "src.server.config",
    "AppResources": "src.server.resources",
    "RedisServiceDiscovery": "src.server.discovery",
    "ServiceDiscovery": "src.server.discovery",
    "ServiceDiscoveryError": "src.server.discovery",
    "RestartError": "src.server.services",
    "RestartResult": "src.server.services",
    "ServiceController": "src.server.services",
    "ServiceDefinition": "src.server.services",
    "ServiceHealthChecker": "src.server.services",
    "ServiceRegistry": "src.server.services",
    "ServiceStatus": "src.server.services",
    "WebSocketHub": "src.server.websocket",
    "NotificationManager": "src.server.notifications",
    "BackfillManager": "src.server.market_data",
    "BackfillJob": "src.server.market_data",
    "MarketDataCatalog": "src.server.market_data",
    "MarketDataServiceClient": "src.server.market_data",
    "MarketSubscriptionStreamManager": "src.server.market_stream",
    "MarketSubscriptionCoordinator": "src.server.market_subscriptions",
    "MarketDataBackfillWorker": "src.server.backfill_worker",
    "RiskServiceClient": "src.server.risk",
    "SimulationServiceClient": "src.server.simulation",
    "StrategyServiceClient": "src.server.strategy",
}


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if not target:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = import_module(target)
    return getattr(module, name)


def __dir__() -> list[str]:
    return sorted(set(globals()).union(_EXPORTS))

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
    "SimulationServiceClient",
    "StrategyServiceClient",
]
