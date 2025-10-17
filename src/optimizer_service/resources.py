"""Dependency container for the optimizer FastAPI application."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

from ..app_logging.config import LoggingConfig
from ..queue_manager.queue import TaskQueue
from ..redis_client.manager import RedisClientManager
from .plan_store import OptimizerPlanStore
from .plan_repository import OptimizerPlanRepository
from .repository import OptimizerJobRepository

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..database.engine import AsyncEngine
    from ..redis_client.pubsub import PubSubChannel
    from .service import OptimizerEngine
    from .generation import StrategyGenerator

__all__ = ["OptimizerServiceResources"]


@dataclass(slots=True)
class OptimizerServiceResources:
    """Collection of injectable dependencies for the optimizer service."""

    logging_config: LoggingConfig | None = None
    redis_manager: RedisClientManager | None = None
    database_factory: Callable[[], "AsyncEngine"] | None = None
    repository: OptimizerJobRepository | None = None
    plan_repository: OptimizerPlanRepository | None = None
    queue: TaskQueue | None = None
    publisher: "PubSubChannel" | None = None
    engine: "OptimizerEngine" | None = None
    generator: "StrategyGenerator" | None = None
    plan_store: OptimizerPlanStore | None = None
