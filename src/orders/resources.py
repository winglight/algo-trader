"""Resource container for the Orders service."""


from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Optional

from src.app_logging.config import LoggingConfig
from src.common.broker import BrokerClientSupervisor, BrokerRunnerClient
from src.redis_client.manager import RedisClientManager
from .repository import OrderRepository, TradeLogRepository

if TYPE_CHECKING:  # pragma: no cover - for typing only
    from src.database.engine import AsyncEngine
    from src.redis_client.pubsub import PubSubChannel

__all__ = ["OrdersServiceResources"]


@dataclass(slots=True)
class OrdersServiceResources:
    """Collection of dependencies used by the Orders FastAPI application."""

    logging_config: LoggingConfig | None = None
    redis_manager: RedisClientManager | None = None
    database_factory: Optional[Callable[[], "AsyncEngine"]] = None
    ib_client_factory: Optional[Callable[[], BrokerRunnerClient]] = None
    ib_client_supervisor: BrokerClientSupervisor | None = None
    repository: OrderRepository | None = None
    trade_log_repository: TradeLogRepository | None = None
    publisher: Optional["PubSubChannel"] = None
