"""Service monitoring and restart management utilities."""

from __future__ import annotations

import asyncio
import shlex
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Awaitable, Callable, Iterable, Mapping
from urllib import request as urllib_request

__all__ = [
    "ManagedServiceConfig",
    "RestartError",
    "RestartResult",
    "ServiceController",
    "ServiceDefinition",
    "ServiceHealthChecker",
    "ServiceRegistry",
    "ServiceStatus",
    "parse_managed_services",
]


@dataclass(slots=True, frozen=True)
class ManagedServiceConfig:
    """Configuration describing a managed backend service."""

    name: str
    health_url: str | None = None
    restart_command: tuple[str, ...] | None = None
    log_path: str | None = None
    metadata: Mapping[str, str] = field(default_factory=dict)


@dataclass(slots=True, frozen=True)
class ServiceDefinition:
    """Runtime representation of a managed service."""

    name: str
    health_url: str | None = None
    restart_command: tuple[str, ...] | None = None
    log_path: str | None = None
    metadata: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_config(cls, config: ManagedServiceConfig) -> "ServiceDefinition":
        return cls(
            name=config.name,
            health_url=config.health_url,
            restart_command=config.restart_command,
            log_path=config.log_path,
            metadata=dict(config.metadata),
        )


class ServiceNotFoundError(KeyError):
    """Raised when attempting to access an unknown service."""


class RestartError(RuntimeError):
    """Raised when a service restart operation fails."""


@dataclass(slots=True, frozen=True)
class ServiceStatus:
    """Health check result for a managed service."""

    service: ServiceDefinition
    status: str
    healthy: bool
    last_checked: datetime
    latency_ms: float | None = None
    error: str | None = None
    status_code: int | None = None

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "name": self.service.name,
            "status": self.status,
            "healthy": self.healthy,
            "last_checked": self.last_checked.isoformat(),
            "latency_ms": self.latency_ms,
            "error": self.error,
            "status_code": self.status_code,
            "health_url": self.service.health_url,
        }
        if self.service.log_path:
            payload["log_path"] = self.service.log_path
        if self.service.metadata:
            payload["metadata"] = dict(self.service.metadata)
        return payload


@dataclass(slots=True, frozen=True)
class RestartResult:
    """Outcome of a restart command for a service."""

    service: ServiceDefinition
    command: tuple[str, ...]
    return_code: int
    stdout: str
    stderr: str
    duration_ms: float

    def to_dict(self) -> dict[str, object]:
        payload = {
            "service": self.service.name,
            "command": list(self.command),
            "return_code": self.return_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "duration_ms": self.duration_ms,
        }
        if self.service.log_path:
            payload["log_path"] = self.service.log_path
        return payload


class ServiceRegistry:
    """Registry maintaining metadata about managed services."""

    def __init__(self, services: Iterable[ServiceDefinition] | None = None) -> None:
        self._services: dict[str, ServiceDefinition] = {}
        if services:
            for service in services:
                self.register(service)

    def register(self, service: ServiceDefinition) -> None:
        self._services[service.name] = service

    def register_from_config(self, configs: Iterable[ManagedServiceConfig]) -> None:
        for config in configs:
            self.register(ServiceDefinition.from_config(config))

    def get(self, name: str) -> ServiceDefinition:
        try:
            return self._services[name]
        except KeyError as exc:  # pragma: no cover - defensive
            raise ServiceNotFoundError(name) from exc

    def list(self) -> list[ServiceDefinition]:
        return list(self._services.values())

    def __contains__(self, name: str) -> bool:
        return name in self._services


class ServiceHealthChecker:
    """Perform health checks against registered services."""

    def __init__(self, registry: ServiceRegistry, *, timeout: float = 2.0) -> None:
        self._registry = registry
        self._timeout = timeout

    async def check_all(self) -> list[ServiceStatus]:
        return [await self.check(service) for service in self._registry.list()]

    async def check(self, service: ServiceDefinition) -> ServiceStatus:
        now = datetime.now(timezone.utc)

        if not service.health_url:
            return ServiceStatus(
                service=service,
                status="unknown",
                healthy=False,
                last_checked=now,
                latency_ms=None,
                error="Health endpoint not configured",
                status_code=None,
            )

        async def _fetch() -> tuple[int, float]:
            def _request() -> tuple[int, float]:
                inner_start = time.monotonic()
                with urllib_request.urlopen(service.health_url, timeout=self._timeout) as response:
                    status_code = getattr(response, "status", None)
                    if status_code is None:
                        status_code = response.getcode()
                    response.read()  # Drain body to allow connection reuse.
                latency = (time.monotonic() - inner_start) * 1000
                return int(status_code), latency

            return await asyncio.to_thread(_request)

        try:
            status_code, latency_ms = await asyncio.wait_for(_fetch(), timeout=self._timeout)
        except asyncio.TimeoutError:
            return ServiceStatus(
                service=service,
                status="offline",
                healthy=False,
                last_checked=datetime.now(timezone.utc),
                latency_ms=None,
                error="Health check timed out",
                status_code=None,
            )
        except Exception as exc:  # pragma: no cover - network failures hard to deterministically test
            return ServiceStatus(
                service=service,
                status="offline",
                healthy=False,
                last_checked=datetime.now(timezone.utc),
                latency_ms=None,
                error=str(exc),
                status_code=None,
            )

        healthy = 200 <= status_code < 400
        status = "online" if healthy else "degraded"
        return ServiceStatus(
            service=service,
            status=status,
            healthy=healthy,
            last_checked=datetime.now(timezone.utc),
            latency_ms=latency_ms,
            error=None if healthy else f"Health check returned status {status_code}",
            status_code=status_code,
        )


RestartRunner = Callable[[ServiceDefinition, tuple[str, ...]], Awaitable[RestartResult]]


class ServiceController:
    """Execute restart commands for managed services."""

    def __init__(
        self,
        registry: ServiceRegistry,
        *,
        runner: RestartRunner | None = None,
        restart_timeout: float = 30.0,
    ) -> None:
        self._registry = registry
        self._runner = runner or self._default_runner
        self._timeout = restart_timeout

    async def restart_service(self, name: str) -> RestartResult:
        service = self._registry.get(name)
        command = service.restart_command
        if not command:
            raise RestartError(f"Service '{name}' does not define a restart command")

        try:
            return await asyncio.wait_for(self._runner(service, command), timeout=self._timeout)
        except asyncio.TimeoutError as exc:  # pragma: no cover - defensive timeout
            raise RestartError(f"Restart command for '{name}' timed out") from exc

    async def restart_all(self) -> list[RestartResult]:
        results: list[RestartResult] = []
        for service in self._registry.list():
            if not service.restart_command:
                continue
            results.append(await self.restart_service(service.name))
        return results

    async def _default_runner(
        self, service: ServiceDefinition, command: tuple[str, ...]
    ) -> RestartResult:
        start = time.monotonic()
        if len(command) == 1:
            process = await asyncio.create_subprocess_shell(
                command[0],
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        else:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        stdout, stderr = await process.communicate()
        duration_ms = (time.monotonic() - start) * 1000
        return RestartResult(
            service=service,
            command=command,
            return_code=process.returncode,
            stdout=stdout.decode("utf-8", errors="replace"),
            stderr=stderr.decode("utf-8", errors="replace"),
            duration_ms=duration_ms,
        )


def parse_managed_services(value: str | None) -> tuple[ManagedServiceConfig, ...]:
    """Parse managed service definitions from an environment variable string."""

    if not value:
        return tuple()

    services: list[ManagedServiceConfig] = []
    for raw_entry in value.split(";"):
        entry = raw_entry.strip()
        if not entry:
            continue
        parts = [part.strip() for part in entry.split("|")]
        if not parts:
            continue
        name = parts[0]
        if not name:
            continue
        health_url = (parts[1] or None) if len(parts) > 1 else None
        command: tuple[str, ...] | None = None
        if len(parts) > 2 and parts[2]:
            command = tuple(shlex.split(parts[2]))
        log_path = (parts[3] or None) if len(parts) > 3 else None
        metadata: dict[str, str] = {}
        if len(parts) > 4 and parts[4]:
            for kv in parts[4].split(","):
                key, sep, value_part = kv.partition("=")
                if not sep:
                    continue
                metadata[key.strip()] = value_part.strip()
        services.append(
            ManagedServiceConfig(
                name=name,
                health_url=health_url,
                restart_command=command,
                log_path=log_path,
                metadata=metadata,
            )
        )
    return tuple(services)
