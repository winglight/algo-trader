"""Resource container for the Market Data API service."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..app_logging.config import LoggingConfig
from ..redis_client.manager import RedisClientManager
from .storage import HistoricalDataProvider, LocalDataIndexer

__all__ = ["MarketDataApiResources"]


@dataclass(slots=True)
class MarketDataApiResources:
    """Runtime dependencies for the Market Data API service."""

    provider: HistoricalDataProvider | None = None
    indexer: LocalDataIndexer | None = None
    base_path: Path = Path("data/market_data")
    logging_config: LoggingConfig | None = None
    redis_manager: RedisClientManager | None = None

