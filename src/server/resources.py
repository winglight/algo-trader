"""Resource container used by the FastAPI application."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, Mapping

from ..app_logging.config import LoggingConfig
from ..queue_manager.queue import TaskQueue
from ..redis_client.manager import RedisClientManager

if TYPE_CHECKING:  # pragma: no cover - used for type hints only
    from .websocket import WebSocketHub
    from .notifications import NotificationManager
    from .services import ServiceController, ServiceHealthChecker, ServiceRegistry
    from .market_data import BackfillManager, MarketDataCatalog

try:  # pragma: no cover - optional dependency
    from ..database.engine import AsyncEngine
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
    websocket_hub: "WebSocketHub | None" = None
    notification_manager: "NotificationManager | None" = None
    service_registry: "ServiceRegistry | None" = None
    service_health_checker: "ServiceHealthChecker | None" = None
    service_controller: "ServiceController | None" = None
    market_data_catalog: "MarketDataCatalog | None" = None
    backfill_manager: "BackfillManager | None" = None
