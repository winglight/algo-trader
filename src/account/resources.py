"""Resource container for the Account service."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, Mapping

from ati_shared_sdk.app_logging.config import LoggingConfig
from ati_shared_sdk.common.broker import BrokerClientSupervisor, BrokerRunnerClient
from ati_shared_sdk.queue_manager.queue import TaskQueue
from ati_shared_sdk.redis_client.manager import RedisClientManager

if TYPE_CHECKING:  # pragma: no cover - for type hints only
    from ati_shared_sdk.database.engine import AsyncEngine
    from ati_shared_sdk.common.market_data.bootstrap import MarketDataSubscriptionBootstrapper
    from .options_repository import OptionAccountRepository
    from .options_service import BrokerAccountEvidencePort, OrdersOwnershipPort

__all__ = ["AccountServiceResources"]


@dataclass(slots=True)
class AccountServiceResources:
    """Collection of resources injected into the Account FastAPI app."""

    logging_config: LoggingConfig | None = None
    redis_manager: RedisClientManager | None = None
    database_factory: Callable[[], "AsyncEngine"] | None = None
    queues: Mapping[str, TaskQueue] = field(default_factory=dict)
    ib_client_factory: Callable[[], BrokerRunnerClient] | None = None
    ib_client_supervisor: BrokerClientSupervisor | None = None
    market_data_helper: "MarketDataSubscriptionBootstrapper | None" = None
    option_account_repository: "OptionAccountRepository | None" = None
    option_broker_evidence: "BrokerAccountEvidencePort | None" = None
    option_orders_ownership: "OrdersOwnershipPort | None" = None
    options_service_tokens: dict[str, str] | None = None
