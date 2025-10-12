"""Service discovery helpers for dynamically registered microservices."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping

from importlib.util import find_spec

if find_spec("redis_client") is not None:  # pragma: no cover - optional dependency
    from redis_client.manager import RedisClientManager
else:  # pragma: no cover - fallback when executed as part of the src package
    from src.redis_client.manager import RedisClientManager

__all__ = [
    "ServiceDiscovery",
    "ServiceDiscoveryError",
    "ServiceInstance",
    "RedisServiceDiscovery",
]


class ServiceDiscoveryError(RuntimeError):
    """Raised when a service discovery backend encounters an error."""


@dataclass(slots=True)
class ServiceInstance:
    """Representation of a discovered service instance."""

    name: str
    url: str
    status: str | None = None
    updated_at: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class ServiceDiscovery:
    """Abstract interface for service discovery implementations."""

    async def get_service(self, name: str) -> ServiceInstance | None:
        """Return metadata for a given service name if available."""

        raise NotImplementedError


class RedisServiceDiscovery(ServiceDiscovery):
    """Service discovery backed by a Redis hash table."""

    def __init__(
        self,
        manager: RedisClientManager,
        *,
        registry_key: str = "services:registry",
    ) -> None:
        self._manager = manager
        self._registry_key = registry_key

    async def get_service(self, name: str) -> ServiceInstance | None:
        client = await self._manager.get_client()
        try:
            raw_value = await client.hget(self._registry_key, name)
        except Exception as exc:  # pragma: no cover - redis runtime errors
            raise ServiceDiscoveryError(f"Failed to query service '{name}'") from exc

        if raw_value is None:
            return None

        if isinstance(raw_value, bytes):
            raw_text = raw_value.decode("utf-8", errors="ignore").strip()
        else:
            raw_text = str(raw_value).strip()

        if not raw_text:
            return None

        payload: Mapping[str, Any]
        if raw_text.startswith("{"):
            try:
                loaded = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                raise ServiceDiscoveryError(
                    f"Service '{name}' registration payload is invalid JSON"
                ) from exc
            if not isinstance(loaded, Mapping):
                raise ServiceDiscoveryError(
                    f"Service '{name}' registration payload must be an object"
                )
            payload = loaded
        else:
            payload = {"url": raw_text}

        url = self._extract_url(payload)
        if not url:
            return None

        status = self._coerce_str(payload.get("status"))
        updated_at = self._coerce_str(payload.get("updated_at"))
        metadata = self._extract_metadata(payload)
        return ServiceInstance(
            name=name,
            url=url,
            status=status,
            updated_at=updated_at,
            metadata=metadata,
        )

    @staticmethod
    def _extract_url(payload: Mapping[str, Any]) -> str | None:
        candidates = ("url", "base_url", "endpoint", "address")
        for key in candidates:
            value = payload.get(key)
            if isinstance(value, str):
                trimmed = value.strip()
                if trimmed:
                    return trimmed
        host = payload.get("host")
        port = payload.get("port")
        if isinstance(host, str) and host.strip():
            scheme = RedisServiceDiscovery._coerce_str(payload.get("scheme")) or "http"
            if isinstance(port, (int, float)):
                port_str = str(int(port))
            elif isinstance(port, str) and port.strip():
                port_str = port.strip()
            else:
                port_str = ""
            if port_str:
                return f"{scheme}://{host.strip()}:{port_str}"
            return f"{scheme}://{host.strip()}"
        return None

    @staticmethod
    def _coerce_str(value: Any) -> str | None:
        if isinstance(value, str):
            text = value.strip()
            return text if text else None
        if isinstance(value, (int, float)):
            return str(value)
        if isinstance(value, datetime):
            return value.isoformat()
        return None

    @staticmethod
    def _extract_metadata(payload: Mapping[str, Any]) -> dict[str, Any]:
        metadata = payload.get("metadata")
        if isinstance(metadata, Mapping):
            return dict(metadata)
        return {
            key: value
            for key, value in payload.items()
            if key
            not in {
                "url",
                "base_url",
                "endpoint",
                "address",
                "host",
                "port",
                "scheme",
                "status",
                "updated_at",
                "metadata",
            }
        }
