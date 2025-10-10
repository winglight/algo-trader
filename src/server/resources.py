"""Resource container used by the FastAPI application."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Mapping

from app_logging.config import LoggingConfig
from queue_manager.queue import TaskQueue
from redis_client.manager import RedisClientManager

try:  # pragma: no cover - optional dependency
    from database.engine import AsyncEngine
except Exception:  # pragma: no cover - fallback for optional database module
    AsyncEngine = object  # type: ignore[assignment]


__all__ = ["AppResources"]


@dataclass(slots=True)
class AppResources:
    """Collection of shared resources injected into the FastAPI app."""

    logging_config: LoggingConfig | None = None
    redis_manager: RedisClientManager | None = None
    database_factory: Callable[[], AsyncEngine] | None = None
    queues: Mapping[str, TaskQueue] = field(default_factory=dict)
