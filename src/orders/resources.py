"""Resource container for the Orders service."""


from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Optional

from ati_shared_sdk.app_logging.config import LoggingConfig
from ati_shared_sdk.common.broker import BrokerClientSupervisor, BrokerRunnerClient
from ati_shared_sdk.redis_client.manager import RedisClientManager
from .repository import OrderRepository, TradeLogRepository

if TYPE_CHECKING:  # pragma: no cover - for typing only
    from ati_shared_sdk.database.engine import AsyncEngine
    from ati_shared_sdk.redis_client.pubsub import PubSubChannel
    from .options_leases import OptionWriterLeaseRepository
    from .options_lease_service import OptionContextGuard
    from .options_collector import OptionJournalCollector
    from .options_ownership_evidence import OptionOwnershipRepository
    from .options_groups import OptionOrderGroupRepository
    from ati_shared_sdk.common.options.protection import OptionProtectionClient
    from ati_shared_sdk.common.options.account_client import OptionAccountClient
    from ati_shared_sdk.common.options.market import OptionMarketClient
    from .exposure_dispatch import LegacyExposureAdmission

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
    options_service_tokens: dict[str, str] | None = None
    option_writer_repository: "OptionWriterLeaseRepository | None" = None
    option_context_guard: "OptionContextGuard | None" = None
    option_journal_collector: "OptionJournalCollector | None" = None
    option_ownership_repository: "OptionOwnershipRepository | None" = None
    option_group_repository: "OptionOrderGroupRepository | None" = None
    option_protection_client: "OptionProtectionClient | None" = None
    option_account_client: "OptionAccountClient | None" = None
    option_market_client: "OptionMarketClient | None" = None
    exposure_admission: "LegacyExposureAdmission | None" = None
    assessment_gate: object | None = None
