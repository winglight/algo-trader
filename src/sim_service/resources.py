"""Dependency container for the Simulation service."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

from src.app_logging.config import LoggingConfig
from src.redis_client.manager import RedisClientManager

if TYPE_CHECKING:  # pragma: no cover - type checking only
    from src.database.engine import AsyncEngine
    from .repository import SimulationRepository

__all__ = ["SimulationServiceResources"]


@dataclass(slots=True)
class SimulationServiceResources:
    """Collection of optional dependencies used by the Simulation service."""

    logging_config: LoggingConfig | None = None
    redis_manager: RedisClientManager | None = None
    database_factory: Callable[[], "AsyncEngine"] | None = None
    repository: "SimulationRepository | None" = None
