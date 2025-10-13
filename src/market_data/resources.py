"""Resource container for the Market Data API service."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from ..app_logging.config import LoggingConfig
from ..redis_client.manager import RedisClientManager
from .storage import HistoricalDataProvider, LocalDataIndexer

if TYPE_CHECKING:  # pragma: no cover - hints only
    from ..ib.client import IBAsyncClient
    from ..ib.config import IBGatewaySettings
    from ..redis_client.pubsub import PubSubChannel
    from .config import MarketDataServiceSettings
    from .persistence import ParquetPersistenceWorker
    from .service import MarketDataService

__all__ = ["MarketDataApiResources"]


@dataclass(slots=True)
class MarketDataApiResources:
    """Runtime dependencies for the Market Data API service."""

    provider: HistoricalDataProvider | None = None
    indexer: LocalDataIndexer | None = None
    base_path: Path = Path("data/market_data")
    logging_config: LoggingConfig | None = None
    redis_manager: RedisClientManager | None = None
    market_data_service: "MarketDataService | None" = None
    market_data_service_settings: "MarketDataServiceSettings | None" = None
    ib_gateway_settings: "IBGatewaySettings | None" = None
    ib_client_factory: Callable[[], "IBAsyncClient"] | None = None
    redis_pubsub: "PubSubChannel | None" = None
    persistence_worker: "ParquetPersistenceWorker | None" = None
    auto_start_market_data_service: bool = False

