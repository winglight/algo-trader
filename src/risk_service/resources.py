"""Dependency container for the Risk service."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable

from ati_shared_sdk.app_logging.config import LoggingConfig
from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.common.risk.engine import RiskEngine
from ati_shared_sdk.common.risk.repository import RiskRuleRepository
from ati_shared_sdk.common.market_data.bootstrap import MarketDataSubscriptionBootstrapper
from ati_shared_sdk.common.discovery import ServiceDiscovery
from ati_shared_sdk.shared import ServiceConfigResolver

if TYPE_CHECKING:  # pragma: no cover - for typing only
    from ati_shared_sdk.database.engine import AsyncEngine
    from ati_shared_sdk.redis_client.pubsub import PubSubChannel
    from ati_shared_sdk.common.strategy_orders_api import AsyncOrdersClient
    from .state import RiskStateStore
    from .subscribers import RiskDataMonitor
    from .exposure_repository import ExposureRepository
    from .exposure_service import AccountEvidencePort

__all__ = ["RiskServiceResources"]


@dataclass(slots=True)
class RiskServiceResources:
    """Collection of optional dependencies for the Risk service application."""

    logging_config: LoggingConfig | None = None
    redis_manager: RedisClientManager | None = None
    engine: RiskEngine | None = None
    publisher: "PubSubChannel" | None = None
    database_factory: Callable[[], "AsyncEngine"] | None = None
    repository: RiskRuleRepository | None = None
    state_store: "RiskStateStore" | None = None
    monitor: "RiskDataMonitor" | None = None
    market_data_helper: MarketDataSubscriptionBootstrapper | None = None
    orders_client: "AsyncOrdersClient" | None = None
    service_discovery: ServiceDiscovery | None = None
    orders_config_resolver: ServiceConfigResolver | None = None
    market_data_config_resolver: ServiceConfigResolver | None = None
    account_config_resolver: ServiceConfigResolver | None = None
    global_runtime: object | None = None
    exposure_repository: ExposureRepository | None = None
    exposure_account_evidence: AccountEvidencePort | None = None
    exposure_certified_sources: dict[str, frozenset[str]] = field(default_factory=dict)
    options_service_tokens: dict[str, str] | None = None
    option_guardian_orders: object | None = None
    option_guardian_market: object | None = None
    option_guardian_enabled: bool = False
    option_entry_policy_provider: object | None = None
    account_admission_runner: object | None = None
