"""Utilities for registering service instances in Redis."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping

from .manager import RedisClientManager

LOGGER = logging.getLogger(__name__)

__all__ = [
    "ServiceRegistrationConfig",
    "ServiceRegistrationError",
    "ServiceRegistrar",
]


class ServiceRegistrationError(RuntimeError):
    """Raised when registering or unregistering a service fails."""


@dataclass(slots=True)
class ServiceRegistrationConfig:
    """Configuration describing how a service should appear in Redis."""

    name: str
    """Logical service name used as the hash field."""

    registry_key: str = "services:registry"
    """Redis hash key storing service registrations."""

    url: str | None = None
    """Explicit service URL; if omitted ``scheme://host:port`` is used."""

    scheme: str = "http"
    """Scheme used when constructing the URL."""

    host: str = "127.0.0.1"
    """Hostname or IP address advertised for the service."""

    port: int | None = None
    """Port exposed by the service; optional when an explicit ``url`` is provided."""

    status: str = "online"
    """Human readable service status stored alongside the registration."""

    metadata: Mapping[str, Any] = field(default_factory=dict)
    """Additional metadata bundled with the registration payload."""

    heartbeat_interval: float = 30.0
    """Interval in seconds between heartbeat updates. ``0`` disables heartbeats."""

    def resolved_url(self) -> str:
        """Return the URL advertised for the service."""

        if self.url:
            return self.url.rstrip("/")

        host = (self.host or "127.0.0.1").strip()
        scheme = (self.scheme or "http").strip() or "http"

        if self.port:
            return f"{scheme}://{host}:{int(self.port)}"
        return f"{scheme}://{host}"

    def payload(self) -> dict[str, Any]:
        """Build the JSON serialisable payload stored in Redis."""

        now = datetime.now(timezone.utc).isoformat()
        metadata: dict[str, Any] = dict(self.metadata) if self.metadata else {}
        return {
            "url": self.resolved_url(),
            "status": self.status,
            "updated_at": now,
            "metadata": metadata,
        }


class ServiceRegistrar:
    """Persist service registration details to Redis and keep them fresh."""

    def __init__(self, manager: RedisClientManager, config: ServiceRegistrationConfig) -> None:
        self._manager = manager
        self._config = config
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        """Register the service and start the heartbeat loop."""

        async with self._lock:
            await self._write_registration()

            interval = max(0.0, float(self._config.heartbeat_interval))
            if interval <= 0:
                return

            if self._task is not None and not self._task.done():
                return

            self._stop_event.clear()
            self._task = asyncio.create_task(self._heartbeat_loop(interval))

    async def stop(self) -> None:
        """Stop heartbeats and remove the registration from Redis."""

        async with self._lock:
            if self._task is not None:
                self._stop_event.set()
                try:
                    await self._task
                finally:
                    self._task = None

            await self._remove_registration()

    async def _heartbeat_loop(self, interval: float) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
                except asyncio.TimeoutError:
                    try:
                        await self._write_registration()
                    except ServiceRegistrationError:
                        LOGGER.exception("Failed to refresh service registration")
                        # Continue looping so we can try again on the next interval.
                        continue
        finally:
            self._stop_event.clear()

    async def _write_registration(self) -> None:
        client = await self._manager.get_client()
        payload = self._config.payload()
        try:
            await client.hset(
                self._config.registry_key,
                self._config.name,
                json.dumps(payload, separators=(",", ":")),
            )
        except Exception as exc:  # pragma: no cover - redis runtime errors
            raise ServiceRegistrationError("Failed to register service in Redis") from exc

    async def _remove_registration(self) -> None:
        client = await self._manager.get_client()
        try:
            await client.hdel(self._config.registry_key, self._config.name)
        except Exception as exc:  # pragma: no cover - redis runtime errors
            raise ServiceRegistrationError("Failed to unregister service from Redis") from exc
