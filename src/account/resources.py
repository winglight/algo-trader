"""Resource container for the Account service."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, Mapping

from ..app_logging.config import LoggingConfig
from ..queue_manager.queue import TaskQueue
from ..redis_client.manager import RedisClientManager
from ..ib.supervisor import IBClientSupervisor

if TYPE_CHECKING:  # pragma: no cover - for type hints only
    from ..database.engine import AsyncEngine
    from ..ib.client import IBAsyncClient
    from ..common.market_data.bootstrap import MarketDataSubscriptionBootstrapper

__all__ = ["AccountServiceResources"]


@dataclass(slots=True)
class AccountServiceResources:
    """Collection of resources injected into the Account FastAPI app."""

    logging_config: LoggingConfig | None = None
    redis_manager: RedisClientManager | None = None
    database_factory: Callable[[], "AsyncEngine"] | None = None
    queues: Mapping[str, TaskQueue] = field(default_factory=dict)
    ib_client_factory: Callable[[], "IBAsyncClient"] | None = None
    ib_client_supervisor: IBClientSupervisor | None = None
    market_data_helper: "MarketDataSubscriptionBootstrapper | None" = None
