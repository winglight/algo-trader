"""Service discovery helpers for dynamically registered microservices."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
import ast
from datetime import datetime
from time import monotonic
from typing import Any, Awaitable, Callable, Mapping, Sequence
from urllib.parse import urljoin, urlsplit, urlunsplit


from ati_shared_sdk.redis_client.manager import RedisClientManager

__all__ = [
    "ServiceDiscovery",
    "ServiceDiscoveryError",
    "ServiceInstance",
    "RedisServiceDiscovery",
    "ServiceEndpointResolver",
    "build_service_url",
    "normalize_service_url",
]


LOGGER = logging.getLogger(__name__)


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

    async def list_services(self) -> Mapping[str, ServiceInstance]:
        """Return every currently registered service when supported."""

        return {}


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

        return self._parse_instance(name, raw_value)

    async def list_services(self) -> Mapping[str, ServiceInstance]:
        client = await self._manager.get_client()
        try:
            registrations = await client.hgetall(self._registry_key)
        except Exception as exc:  # pragma: no cover - redis runtime errors
            raise ServiceDiscoveryError("Failed to list registered services") from exc

        services: dict[str, ServiceInstance] = {}
        for raw_name, raw_value in registrations.items():
            if isinstance(raw_name, bytes):
                name = raw_name.decode("utf-8", errors="ignore").strip()
            else:
                name = str(raw_name).strip()
            if not name:
                continue
            instance = self._parse_instance(name, raw_value)
            if instance is not None:
                services[name] = instance
        return services

    @classmethod
    def _parse_instance(
        cls,
        name: str,
        raw_value: object,
    ) -> ServiceInstance | None:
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

        url = cls._extract_url(payload)
        if not url:
            return None

        status = cls._coerce_str(payload.get("status"))
        updated_at = cls._coerce_str(payload.get("updated_at"))
        metadata = cls._extract_metadata(payload)
        return ServiceInstance(
            name=name,
            url=url,
            status=status,
            updated_at=updated_at,
            metadata=metadata,
        )

    @staticmethod
    def _extract_url(payload: Mapping[str, Any]) -> str | None:
        remote_ip = _extract_remote_ip(payload)
        if remote_ip:
            fallback_url = None
            raw_url = payload.get("url")
            if isinstance(raw_url, str) and raw_url.strip():
                fallback_url = raw_url.strip()
            url_from_remote = _build_remote_url(
                remote_ip,
                fallback_url=fallback_url,
                scheme=RedisServiceDiscovery._coerce_str(payload.get("scheme")),
                port=payload.get("port"),
            )
            if url_from_remote:
                return url_from_remote
        meta = payload.get("metadata")
        if isinstance(meta, Mapping):
            cfg = meta.get("config")
            if isinstance(cfg, Mapping):
                rest = cfg.get("rest")
                if isinstance(rest, Mapping):
                    bu = rest.get("base_url")
                    if isinstance(bu, str) and bu.strip():
                        return bu.strip()
            elif isinstance(cfg, str) and cfg.strip():
                text = cfg.strip()
                try:
                    loaded = ast.literal_eval(text)
                except Exception:
                    loaded = None
                if isinstance(loaded, Mapping):
                    rest = loaded.get("rest")
                    if isinstance(rest, Mapping):
                        bu = rest.get("base_url")
                        if isinstance(bu, str) and bu.strip():
                            return bu.strip()
            for key in ("rest_base_url", "api_base_url", "api_url", "base_url", "endpoint", "url"):
                mv = meta.get(key)
                if isinstance(mv, str) and mv.strip():
                    return mv.strip()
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
                "remote_ip",
                "metadata",
            }
        }


def normalize_service_url(url: str | None, *, default_scheme: str = "http") -> str | None:
    """Return a normalized service URL or ``None`` when the input is empty."""

    if url is None:
        return None

    text = url.strip()
    if not text:
        return None

    normalized = text
    if "://" not in normalized:
        stripped = normalized.lstrip("/")
        if not stripped:
            return None
        normalized = f"{default_scheme}://{stripped}"
    try:
        parts = urlsplit(normalized)
        host = parts.hostname or ""
        if host == "0.0.0.0":
            netloc = f"127.0.0.1:{parts.port}" if parts.port else "127.0.0.1"
            normalized = urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    except Exception:
        pass
    return normalized.rstrip("/")


def build_service_url(
    instance: ServiceInstance | None,
    *,
    metadata_keys: Sequence[str] | None = None,
    default: str | None = None,
) -> str | None:
    """Derive a usable URL from discovery metadata with fallbacks."""

    remote_base: str | None = None
    if instance is not None:
        remote_ip = _extract_remote_ip(instance.metadata or {})
        if remote_ip:
            remote_url = _build_remote_url(
                remote_ip,
                fallback_url=instance.url,
            )
            if remote_url:
                normalized = normalize_service_url(remote_url)
                if normalized:
                    if metadata_keys is None:
                        return normalized
                    # Remote placement changes the address, not the endpoint
                    # requested by a caller (for example health_path).
                    remote_base = normalized
    keys = metadata_keys or (
        "rest_base_url",
        "api_base_url",
        "api_url",
        "base_url",
        "endpoint",
        "url",
    )
    absolute_metadata: list[str] = []
    relative_metadata: list[str] = []
    metadata = instance.metadata if instance is not None else {}
    if isinstance(metadata, Mapping):
        for key in keys:
            value = metadata.get(key)
            if not isinstance(value, str):
                continue
            text = value.strip()
            if not text:
                continue
            if "://" in text:
                absolute_metadata.append(text)
            else:
                base = remote_base or (instance.url if instance is not None else default)
                if base:
                    normalized_base = normalize_service_url(base)
                    effective_base = normalized_base or base
                    base_url = (
                        effective_base
                        if effective_base.endswith("/")
                        else f"{effective_base}/"
                    )
                    relative_metadata.append(urljoin(base_url, text.lstrip("/")))
        # Generic REST configuration is a base URL, never an explicit health
        # endpoint. It must not outrank a caller's requested relative path.
        cfg = metadata.get("config") if metadata_keys is None else None
        if isinstance(cfg, Mapping):
            rest = cfg.get("rest")
            if isinstance(rest, Mapping):
                bu = rest.get("base_url")
                if isinstance(bu, str) and bu.strip():
                    absolute_metadata.append(bu.strip())
        elif isinstance(cfg, str) and cfg.strip():
            text = cfg.strip()
            try:
                loaded = ast.literal_eval(text)
            except Exception:
                loaded = None
            if isinstance(loaded, Mapping):
                rest = loaded.get("rest")
                if isinstance(rest, Mapping):
                    bu = rest.get("base_url")
                    if isinstance(bu, str) and bu.strip():
                        absolute_metadata.append(bu.strip())
    fallback_candidates: list[str] = []
    if metadata_keys is not None and default:
        fallback_candidates.append(default)
    if remote_base:
        fallback_candidates.append(remote_base)
    if instance is not None:
        fallback_candidates.append(instance.url)
    if default:
        fallback_candidates.append(default)

    for bucket in (absolute_metadata, relative_metadata, fallback_candidates):
        for candidate in bucket:
            normalized = normalize_service_url(candidate)
            if normalized:
                return normalized
    return None


def _extract_remote_ip(payload: Mapping[str, Any]) -> str | None:
    candidates = ("remote_ip", "remote-ip")
    for key in candidates:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    config = payload.get("config")
    if isinstance(config, Mapping):
        rest = config.get("rest")
        if isinstance(rest, Mapping):
            for key in candidates:
                value = rest.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    metadata = payload.get("metadata")
    if isinstance(metadata, Mapping):
        for key in candidates:
            value = metadata.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        config = metadata.get("config")
        if isinstance(config, Mapping):
            rest = config.get("rest")
            if isinstance(rest, Mapping):
                for key in candidates:
                    value = rest.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
    return None


def _build_remote_url(
    remote_ip: str | None,
    *,
    fallback_url: str | None = None,
    scheme: str | None = None,
    port: Any | None = None,
) -> str | None:
    if not remote_ip:
        return None
    text = remote_ip.strip()
    if not text:
        return None
    if "://" in text:
        return text.rstrip("/")
    host = text
    remote_port: int | None = None
    if ":" in text:
        host_part, port_part = text.rsplit(":", 1)
        if host_part.strip() and port_part.strip().isdigit():
            host = host_part.strip()
            remote_port = int(port_part.strip())
    fallback_scheme: str | None = None
    fallback_port: int | None = None
    if fallback_url:
        try:
            parts = urlsplit(fallback_url)
        except Exception:
            parts = None
        if parts is not None:
            if parts.scheme:
                fallback_scheme = parts.scheme
            if parts.port:
                fallback_port = parts.port
    scheme_value = (fallback_scheme or scheme or "http").strip() or "http"
    if remote_port is None:
        if isinstance(port, (int, float)):
            remote_port = int(port)
        elif isinstance(port, str) and port.strip().isdigit():
            remote_port = int(port.strip())
    if remote_port is None:
        remote_port = fallback_port
    if remote_port is None:
        return f"{scheme_value}://{host}"
    return f"{scheme_value}://{host}:{int(remote_port)}"


class ServiceEndpointResolver:
    """Cache-aware helper resolving service URLs via discovery."""

    def __init__(
        self,
        discovery: ServiceDiscovery | None,
        name: str,
        *,
        default_url: str | None = None,
        metadata_keys: Sequence[str] | None = None,
        refresh_interval: float = 5.0,
        resolver: Callable[[str], Awaitable[ServiceInstance | None]] | None = None,
    ) -> None:
        self._discovery = discovery
        self._name = name
        self._default_url = normalize_service_url(default_url)
        self._metadata_keys = metadata_keys
        self._refresh_interval = max(0.0, refresh_interval)
        self._current_url = self._default_url
        self._last_refresh = 0.0
        self._lock = asyncio.Lock()
        self._resolver = resolver

    @property
    def name(self) -> str:
        return self._name

    def current(self) -> str | None:
        """Return the cached URL without performing discovery."""

        return self._current_url or self._default_url

    def set_default(self, url: str | None) -> None:
        """Update the fallback URL used when discovery has no entry."""

        self._default_url = normalize_service_url(url)
        if self._current_url is None:
            self._current_url = self._default_url

    async def resolve(self) -> str | None:
        """Return the latest known URL, refreshing if required."""

        return await self.refresh(force=False)

    async def refresh(self, *, force: bool = False) -> str | None:
        """Refresh the cached URL when the refresh interval expires."""

        if self._discovery is None and self._resolver is None:
            return self.current()

        async with self._lock:
            if not force and self._refresh_interval:
                elapsed = monotonic() - self._last_refresh
                if elapsed < self._refresh_interval:
                    return self.current()
            self._last_refresh = monotonic()

            try:
                if self._resolver is not None:
                    instance = await self._resolver(self._name)
                elif self._discovery is not None:
                    instance = await self._discovery.get_service(self._name)
                else:
                    instance = None
            except ServiceDiscoveryError:
                LOGGER.warning("Service discovery failed for %s", self._name)
                return self.current()
            except Exception:  # pragma: no cover - defensive logging
                LOGGER.exception("Unexpected error resolving service %s", self._name)
                return self.current()

            url = build_service_url(
                instance,
                metadata_keys=self._metadata_keys,
                default=self._default_url,
            )
            normalized = normalize_service_url(url)
            if normalized:
                if normalized != self._current_url:
                    self._current_url = normalized
            else:
                self._current_url = self._default_url
            return self.current()
