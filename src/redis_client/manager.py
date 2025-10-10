"""Async Redis client lifecycle management."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

from .settings import RedisSettings

try:  # pragma: no cover - import guard
    from redis import asyncio as redis_asyncio
except Exception as exc:  # pragma: no cover - handled during runtime
    redis_asyncio = None  # type: ignore[assignment]
    _import_error = exc
else:  # pragma: no cover - executed when redis is installed
    _import_error = None

LOGGER = logging.getLogger(__name__)


class RedisDependencyError(RuntimeError):
    """Raised when ``redis`` dependency is not available."""


class RedisClientManager:
    """Manage a shared ``redis.asyncio.Redis`` client instance."""

    def __init__(self, settings: RedisSettings, *,
                 client_factory: Callable[[dict[str, Any]], Any] | None = None) -> None:
        self._settings = settings
        self._client = None
        self._lock = asyncio.Lock()
        self._client_factory = client_factory

    async def init_pool(self) -> Any:
        """Initialise the Redis client if it has not been created yet."""

        if self._client is not None:
            return self._client

        async with self._lock:
            if self._client is not None:
                return self._client

            client = self._create_client()
            LOGGER.debug("Initialising Redis client with settings: %s", self._settings)
            await client.ping()
            self._client = client
            return self._client

    async def get_client(self) -> Any:
        """Return the cached Redis client, initialising it when required."""

        if self._client is None:
            await self.init_pool()
        return self._client

    async def close(self) -> None:
        """Close the Redis client and reset the cache."""

        if self._client is None:
            return

        LOGGER.debug("Closing Redis client")
        await self._client.close()
        self._client = None

    def _create_client(self) -> Any:
        """Instantiate a ``redis.asyncio.Redis`` client."""

        factory = self._client_factory or self._default_factory
        return factory(self._settings.client_kwargs())

    @staticmethod
    def _default_factory(kwargs: dict[str, Any]) -> Any:
        if redis_asyncio is None:  # pragma: no cover - runtime error branch
            raise RedisDependencyError(
                "redis-py with asyncio support is required to use RedisClientManager"
            ) from _import_error

        return redis_asyncio.Redis(**kwargs)
