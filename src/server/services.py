"""Service monitoring and restart management utilities."""

from __future__ import annotations

import asyncio
import contextlib
import shlex
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Awaitable, Callable, Iterable, Mapping
from urllib.parse import quote, urlparse

import httpx

__all__ = [
    "ManagedServiceConfig",
    "RestartError",
    "RestartResult",
    "ServiceController",
    "ServiceDefinition",
    "ServiceHealthChecker",
    "ServiceRegistry",
    "ServiceRestartContext",
    "ServiceStatus",
    "extract_restart_metadata",
    "normalize_restart_mode",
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
    restart_mode: str | None = None
    docker_container: str | None = None
    docker_host: str | None = None


@dataclass(slots=True, frozen=True)
class ServiceDefinition:
    """Runtime representation of a managed service."""

    name: str
    health_url: str | None = None
    restart_command: tuple[str, ...] | None = None
    log_path: str | None = None
    metadata: Mapping[str, str] = field(default_factory=dict)
    restart_mode: str | None = None
    docker_container: str | None = None
    docker_host: str | None = None

    @classmethod
    def from_config(cls, config: ManagedServiceConfig) -> "ServiceDefinition":
        metadata = dict(config.metadata)
        restart_mode = normalize_restart_mode(config.restart_mode)
        docker_container = _normalize_optional_str(config.docker_container)
        docker_host = _normalize_optional_str(config.docker_host)
        if not restart_mode or (
            restart_mode == "docker" and (not docker_container or not docker_host)
        ):
            extracted_mode, extracted_container, extracted_host = extract_restart_metadata(metadata)
            restart_mode = restart_mode or extracted_mode
            docker_container = docker_container or extracted_container
            docker_host = docker_host or extracted_host
        return cls(
            name=config.name,
            health_url=config.health_url,
            restart_command=config.restart_command,
            log_path=config.log_path,
            metadata=metadata,
            restart_mode=restart_mode,
            docker_container=docker_container,
            docker_host=docker_host,
        )

    def get_restart_context(self) -> "ServiceRestartContext":
        command = self.restart_command
        docker_container = _normalize_optional_str(self.docker_container)
        docker_host = _normalize_optional_str(self.docker_host)
        configured_mode = normalize_restart_mode(self.restart_mode)

        if configured_mode == "disabled":
            return ServiceRestartContext(
                mode=None,
                available=False,
                reason="该服务已禁用重启",
                command=command,
                docker_container=docker_container,
                docker_host=docker_host,
            )

        if configured_mode == "docker":
            if docker_container:
                return ServiceRestartContext(
                    mode="docker",
                    available=True,
                    reason=None,
                    command=command,
                    docker_container=docker_container,
                    docker_host=docker_host,
                )
            return ServiceRestartContext(
                mode="docker",
                available=False,
                reason="未配置容器 ID",
                command=command,
                docker_container=None,
                docker_host=docker_host,
            )

        if configured_mode == "watchdog":
            return ServiceRestartContext(
                mode="watchdog",
                available=True,
                reason=None,
                command=command,
                docker_container=docker_container,
                docker_host=docker_host,
            )

        # Determine fallback behaviour for auto / unspecified modes.
        if configured_mode in {None, "auto"}:
            if docker_container:
                return ServiceRestartContext(
                    mode="docker",
                    available=True,
                    reason=None,
                    command=command,
                    docker_container=docker_container,
                    docker_host=docker_host,
                )
            if command:
                return ServiceRestartContext(
                    mode="command",
                    available=True,
                    reason=None,
                    command=command,
                    docker_container=None,
                    docker_host=docker_host,
                )
            return ServiceRestartContext(
                mode=None,
                available=False,
                reason="未配置重启方式",
                command=None,
                docker_container=None,
                docker_host=docker_host,
            )

        if configured_mode == "command":
            if command:
                return ServiceRestartContext(
                    mode="command",
                    available=True,
                    reason=None,
                    command=command,
                    docker_container=docker_container,
                    docker_host=docker_host,
                )
            return ServiceRestartContext(
                mode="command",
                available=False,
                reason="未配置重启命令",
                command=None,
                docker_container=docker_container,
                docker_host=docker_host,
            )

        # Unknown mode: fallback to command if available, otherwise report unsupported mode.
        if command:
            return ServiceRestartContext(
                mode="command",
                available=True,
                reason=None,
                command=command,
                docker_container=docker_container,
                docker_host=docker_host,
            )
        return ServiceRestartContext(
            mode=None,
            available=False,
            reason=f"未知的重启模式: {configured_mode}",
            command=None,
            docker_container=docker_container,
            docker_host=docker_host,
        )


@dataclass(slots=True, frozen=True)
class ServiceRestartContext:
    """Derived restart metadata for a service."""

    mode: str | None
    available: bool
    reason: str | None
    command: tuple[str, ...] | None
    docker_container: str | None
    docker_host: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "mode": self.mode,
            "available": self.available,
            "reason": self.reason,
            "command": list(self.command) if self.command else None,
            "docker_container": self.docker_container,
            "docker_host": self.docker_host,
        }


def _normalize_optional_str(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    return text or None


def _is_local_health_url(url: str | None) -> bool:
    if not url:
        return True
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return True
    return host in {"localhost", "127.0.0.1", "::1", "0.0.0.0"}


def _looks_like_local_backend_restart_command(command: tuple[str, ...] | None) -> bool:
    if not command:
        return False
    tokens: list[str]
    if len(command) == 1:
        try:
            tokens = shlex.split(command[0])
        except Exception:
            tokens = [command[0]]
    else:
        tokens = list(command)
    if not tokens:
        return False
    head = tokens[0].strip().replace("\\", "/").lower()
    if not (head.endswith("scripts/run/backend.sh") or head.endswith("/backend.sh") or head == "backend.sh"):
        return False
    return any(str(token).strip().lower() == "restart" for token in tokens[1:])


def normalize_restart_mode(value: str | None) -> str | None:
    """Normalize restart mode hints to canonical values."""

    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    normalized = text.lower()
    if normalized in {"docker", "container", "docker_api", "docker-remote", "docker-compose"}:
        return "docker"
    if normalized in {"watchdog", "service-watchdog", "service_watchdog"}:
        return "watchdog"
    if normalized in {"command", "shell", "local", "process", "script"}:
        return "command"
    if normalized in {"disabled", "off", "none"}:
        return "disabled"
    if normalized in {"auto", "default", "detect"}:
        return "auto"
    return normalized


def extract_restart_metadata(metadata: Mapping[str, str]) -> tuple[str | None, str | None, str | None]:
    """Extract restart configuration hints from metadata."""

    normalized: dict[str, str] = {}
    for key, value in metadata.items():
        if not isinstance(key, str):
            continue
        normalized_key = key.strip().lower().replace("-", "_")
        normalized_value = _normalize_optional_str(str(value))
        if normalized_key and normalized_value is not None:
            normalized[normalized_key] = normalized_value

    mode = normalize_restart_mode(
        normalized.get("restart_mode") or normalized.get("restart")
    )
    docker_container = (
        normalized.get("docker_container")
        or normalized.get("container_id")
        or normalized.get("container")
        or normalized.get("docker_id")
    )
    docker_host = (
        normalized.get("docker_host")
        or normalized.get("docker_endpoint")
        or normalized.get("docker_api")
        or normalized.get("docker_url")
        or normalized.get("docker_base_url")
    )
    return mode, docker_container, docker_host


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

    def to_dict(self, *, watchdog_available: bool = False) -> dict[str, object]:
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
        restart_context = self.service.get_restart_context()
        # The browser restart route delegates to watchdog, whose target profile
        # owns restart commands/container ids. Discovery need not publish them.
        if watchdog_available and normalize_restart_mode(self.service.restart_mode) != "disabled":
            restart_context = ServiceRestartContext(mode="watchdog", available=True, reason=None, command=None, docker_container=None, docker_host=None)
        payload["restart"] = restart_context.to_dict()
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
    mode: str = "command"
    detail: str | None = None
    status_code: int | None = None

    def to_dict(self) -> dict[str, object]:
        payload = {
            "service": self.service.name,
            "command": list(self.command),
            "return_code": self.return_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "duration_ms": self.duration_ms,
            "mode": self.mode,
            "detail": self.detail,
        }
        if self.service.log_path:
            payload["log_path"] = self.service.log_path
        if self.status_code is not None:
            payload["status_code"] = self.status_code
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
        services = self._registry.list()
        if not services:
            return []
        return list(await asyncio.gather(*(self.check(service) for service in services)))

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
            timeout = httpx.Timeout(
                connect=self._timeout,
                read=self._timeout,
                write=self._timeout,
                pool=self._timeout,
            )
            inner_start = time.monotonic()
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.get(service.health_url)
                await response.aread()
            latency = (time.monotonic() - inner_start) * 1000
            return int(response.status_code), latency

        last_error: str | None = None
        for attempt in range(2):
            try:
                status_code, latency_ms = await asyncio.wait_for(
                    _fetch(), timeout=self._timeout
                )
            except asyncio.TimeoutError:
                last_error = "Health check timed out"
            except httpx.RequestError as exc:
                last_error = str(exc)
            except Exception as exc:  # pragma: no cover - defensive
                last_error = str(exc)
            else:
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
            if attempt == 0:
                await asyncio.sleep(0.15)

        return ServiceStatus(
            service=service,
            status="offline",
            healthy=False,
            last_checked=datetime.now(timezone.utc),
            latency_ms=None,
            error=last_error or "Health check failed",
            status_code=None,
        )


RestartRunner = Callable[[ServiceDefinition, ServiceRestartContext], Awaitable[RestartResult]]


class ServiceController:
    """Execute restart commands for managed services."""

    def __init__(
        self,
        registry: ServiceRegistry,
        *,
        runner: RestartRunner | None = None,
        restart_timeout: float = 120.0,
    ) -> None:
        self._registry = registry
        self._runner = runner or self._default_runner
        self._timeout = restart_timeout

    async def restart_service(self, name: str) -> RestartResult:
        service = self._registry.get(name)
        context = service.get_restart_context()
        if not context.available or context.mode is None:
            reason = context.reason or f"Service '{name}' cannot be restarted"
            raise RestartError(reason)
        if (
            context.mode == "command"
            and _looks_like_local_backend_restart_command(context.command)
            and not _is_local_health_url(service.health_url)
        ):
            raise RestartError(
                "检测到本地进程重启命令用于远程服务地址，当前部署模式可能不匹配；"
                "请使用 restart_mode=docker 并配置 docker_container/docker_host"
            )

        try:
            return await self._runner(service, context)
        except asyncio.TimeoutError as exc:  # pragma: no cover - defensive timeout
            raise RestartError(f"Restart command for '{name}' timed out") from exc

    async def restart_all(self) -> list[RestartResult]:
        results: list[RestartResult] = []
        for service in self._registry.list():
            context = service.get_restart_context()
            if not context.available or context.mode is None:
                continue
            results.append(await self.restart_service(service.name))
        return results

    async def _default_runner(
        self, service: ServiceDefinition, context: ServiceRestartContext
    ) -> RestartResult:
        if context.mode == "docker":
            return await self._restart_docker_container(service, context)
        if context.mode == "command" and context.command:
            return await self._run_command(service, context.command)
        reason = context.reason or "未找到可执行的重启策略"
        raise RestartError(reason)

    async def _run_command(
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
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=self._timeout
            )
        except asyncio.TimeoutError as exc:
            if process.returncode is not None:
                duration_ms = (time.monotonic() - start) * 1000
                return RestartResult(
                    service=service,
                    command=command,
                    return_code=process.returncode,
                    stdout="",
                    stderr="",
                    duration_ms=duration_ms,
                    mode="command",
                    detail=(
                        "重启命令已退出（输出流仍被后台进程持有，忽略输出采集）"
                        if process.returncode == 0
                        else f"重启命令退出码 {process.returncode}（输出采集超时）"
                    ),
                )
            with contextlib.suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                with contextlib.suppress(Exception):
                    await process.wait()
            raise RestartError(
                f"Restart command for '{service.name}' timed out after {self._timeout:.1f}s"
            ) from exc
        except asyncio.CancelledError:
            with contextlib.suppress(ProcessLookupError):
                process.terminate()
            with contextlib.suppress(Exception):
                await process.wait()
            raise
        duration_ms = (time.monotonic() - start) * 1000
        return RestartResult(
            service=service,
            command=command,
            return_code=process.returncode,
            stdout=stdout.decode("utf-8", errors="replace"),
            stderr=stderr.decode("utf-8", errors="replace"),
            duration_ms=duration_ms,
            mode="command",
            detail=(
                "重启命令执行成功"
                if process.returncode == 0
                else f"重启命令退出码 {process.returncode}"
            ),
        )

    async def _restart_docker_container(
        self, service: ServiceDefinition, context: ServiceRestartContext
    ) -> RestartResult:
        container_id = context.docker_container
        if not container_id:
            raise RestartError("未配置容器 ID")

        host = context.docker_host or "http://localhost:2375"
        host = host.strip() or "http://localhost:2375"
        path = f"/containers/{quote(container_id, safe='')}/restart"
        target_url: str
        command_target = f"{host.rstrip('/')}{path}"
        start = time.monotonic()
        try:
            if host.startswith("unix://"):
                socket_path = host.replace("unix://", "", 1).strip().rstrip("/")
                if not socket_path:
                    socket_path = "/var/run/docker.sock"
                command_target = f"unix://{socket_path}{path}"
                transport = httpx.AsyncHTTPTransport(uds=socket_path)
                target_url = path
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://docker",
                    timeout=self._timeout,
                ) as client:
                    response = await client.post(target_url)
            else:
                if "//" not in host:
                    host = f"http://{host}"
                target_url = f"{host.rstrip('/')}{path}"
                command_target = target_url
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.post(target_url)
        except httpx.RequestError as exc:
            duration_ms = (time.monotonic() - start) * 1000
            detail = f"Docker API 请求失败: {exc}".strip()
            return RestartResult(
                service=service,
                command=(
                    "docker-api",
                    "POST",
                    command_target,
                ),
                return_code=1,
                stdout="",
                stderr=str(exc),
                duration_ms=duration_ms,
                mode="docker",
                detail=detail,
            )

        duration_ms = (time.monotonic() - start) * 1000
        success = 200 <= response.status_code < 300
        stderr_text = ""
        stdout_text = ""
        if response.text:
            if success:
                stdout_text = response.text
            else:
                stderr_text = response.text
        elif not success and response.reason_phrase:
            stderr_text = response.reason_phrase
        detail = f"Docker API 响应状态 {response.status_code}"
        return RestartResult(
            service=service,
            command=(
                "docker-api",
                "POST",
                command_target,
            ),
            return_code=0 if success else response.status_code or 1,
            stdout=stdout_text,
            stderr=stderr_text,
            duration_ms=duration_ms,
            mode="docker",
            detail=detail,
            status_code=response.status_code,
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
        restart_mode, docker_container, docker_host = extract_restart_metadata(metadata)
        services.append(
            ManagedServiceConfig(
                name=name,
                health_url=health_url,
                restart_command=command,
                log_path=log_path,
                metadata=metadata,
                restart_mode=restart_mode,
                docker_container=docker_container,
                docker_host=docker_host,
            )
        )
    return tuple(services)
