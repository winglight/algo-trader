"""Resource container for the Market Data API service."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from src.app_logging.config import LoggingConfig
from src.redis_client.manager import RedisClientManager
from src.ib.supervisor import IBClientSupervisor
from .storage import HistoricalDataProvider, LocalDataIndexer

if TYPE_CHECKING:  # pragma: no cover - hints only
    from src.ib.client import IBAsyncClient
    from src.common.ib_gateway import IBGatewaySettings
    from src.redis_client.pubsub import PubSubChannel
    from .config import MarketDataServiceSettings
    from .persistence import ParquetPersistenceWorker
    from .service import MarketDataService
    from .history_cache import HistoryCacheManager

__all__ = ["MarketDataApiResources"]


@dataclass(slots=True)
class MarketDataApiResources:
    """Runtime dependencies for the Market Data API service."""

    provider: HistoricalDataProvider | None = None
    indexer: LocalDataIndexer | None = None
    base_path: Path | str = field(default_factory=lambda: Path("data/market-data"))
    logging_config: LoggingConfig | None = None
    redis_manager: RedisClientManager | None = None
    market_data_service: "MarketDataService | None" = None
    market_data_service_settings: "MarketDataServiceSettings | None" = None
    ib_gateway_settings: "IBGatewaySettings | None" = None
    ib_client_factory: Callable[[], "IBAsyncClient"] | None = None
    ib_client_supervisor: IBClientSupervisor | None = None
    redis_pubsub: "PubSubChannel | None" = None
    persistence_worker: "ParquetPersistenceWorker | None" = None
    history_cache_manager: "HistoryCacheManager | None" = None
    auto_start_market_data_service: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.base_path, Path):
            self.base_path = Path(self.base_path)
        self.base_path.mkdir(parents=True, exist_ok=True)
