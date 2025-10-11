"""Dependency container for the Risk service."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..app_logging.config import LoggingConfig
from ..redis_client.manager import RedisClientManager
from ..risk.engine import RiskEngine

if TYPE_CHECKING:  # pragma: no cover - for typing only
    from ..redis_client.pubsub import PubSubChannel

__all__ = ["RiskServiceResources"]


@dataclass(slots=True)
class RiskServiceResources:
    """Collection of optional dependencies for the Risk service application."""

    logging_config: LoggingConfig | None = None
    redis_manager: RedisClientManager | None = None
    engine: RiskEngine | None = None
    publisher: "PubSubChannel" | None = None
