"""Resource container for the Orders service."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

from ..app_logging.config import LoggingConfig
from ..redis_client.manager import RedisClientManager
from ..ib.supervisor import IBClientSupervisor
from .repository import OrderRepository, TradeLogRepository

if TYPE_CHECKING:  # pragma: no cover - for typing only
    from ..database.engine import AsyncEngine
    from ..ib.client import IBAsyncClient
    from ..redis_client.pubsub import PubSubChannel

__all__ = ["OrdersServiceResources"]


@dataclass(slots=True)
class OrdersServiceResources:
    """Collection of dependencies used by the Orders FastAPI application."""

    logging_config: LoggingConfig | None = None
    redis_manager: RedisClientManager | None = None
    database_factory: Callable[[], "AsyncEngine"] | None = None
    ib_client_factory: Callable[[], "IBAsyncClient"] | None = None
    ib_client_supervisor: IBClientSupervisor | None = None
    repository: OrderRepository | None = None
    trade_log_repository: TradeLogRepository | None = None
    publisher: "PubSubChannel" | None = None
