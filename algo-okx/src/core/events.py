"""Application lifecycle management for the OKX core backend."""

from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass
from typing import Any, Callable

from fastapi import FastAPI

from .dependencies import AppDependencies

__all__ = [
    "LifecycleResource",
    "DatabaseResource",
    "RedisResource",
    "MessageQueueResource",
    "ServiceRegistryResource",
    "WebSocketManagerResource",
    "startup",
    "shutdown",
    "register_event_handlers",
]


LOGGER = logging.getLogger(__name__)


class LifecycleError(RuntimeError):
    """Raised when lifecycle operations encounter unexpected failures."""


@dataclass
class LifecycleResource:
    """Minimal interface implemented by runtime resources."""

    name: str

    async def startup(self) -> None:  # pragma: no cover - interface default
        LOGGER.debug("Resource %s has no startup hook", self.name)

    async def shutdown(self) -> None:  # pragma: no cover - interface default
        LOGGER.debug("Resource %s has no shutdown hook", self.name)


class DatabaseResource(LifecycleResource):
    async def startup(self) -> None:
        LOGGER.info("Connecting to database for %s", self.name)

    async def shutdown(self) -> None:
        LOGGER.info("Disconnecting database for %s", self.name)


class RedisResource(LifecycleResource):
    async def startup(self) -> None:
        LOGGER.info("Initialising Redis client for %s", self.name)

    async def shutdown(self) -> None:
        LOGGER.info("Closing Redis client for %s", self.name)


class MessageQueueResource(LifecycleResource):
    async def startup(self) -> None:
        LOGGER.info("Bootstrapping message queue for %s", self.name)

    async def shutdown(self) -> None:
        LOGGER.info("Stopping message queue for %s", self.name)


class ServiceRegistryResource(LifecycleResource):
    async def startup(self) -> None:
        LOGGER.info("Registering services for %s", self.name)

    async def shutdown(self) -> None:
        LOGGER.info("Unregistering services for %s", self.name)


class WebSocketManagerResource(LifecycleResource):
    async def startup(self) -> None:
        LOGGER.info("Starting WebSocket manager for %s", self.name)

    async def shutdown(self) -> None:
        LOGGER.info("Stopping WebSocket manager for %s", self.name)


def _ensure_coroutine(callable_obj: Callable[..., Any]) -> Callable[..., Any]:
    if inspect.iscoroutinefunction(callable_obj):
        return callable_obj

    async def _wrapper(*args: Any, **kwargs: Any) -> Any:
        result = callable_obj(*args, **kwargs)
        if inspect.isawaitable(result):
            return await result
        return result

    return _wrapper


async def _activate(
    resource: Any,
    name: str,
    factory: Callable[[str], LifecycleResource],
) -> Any:
    lifecycle_resource = resource if resource is not None else factory(name)

    startup_hook = getattr(lifecycle_resource, "startup", None)
    if startup_hook is not None:
        await _ensure_coroutine(startup_hook)()
    return lifecycle_resource


async def _deactivate(resource: Any) -> None:
    if resource is None:
        return
    shutdown_hook = getattr(resource, "shutdown", None)
    if shutdown_hook is not None:
        await _ensure_coroutine(shutdown_hook)()


async def startup(app: FastAPI) -> None:
    """Initialise application resources on startup."""

    dependencies = getattr(app.state, "dependencies", None)
    if not isinstance(dependencies, AppDependencies):
        raise LifecycleError("AppDependencies are not configured on application state")

    dependencies.database = await _activate(
        dependencies.database,
        "database",
        lambda name: DatabaseResource(name=name),
    )
    dependencies.redis = await _activate(
        dependencies.redis,
        "redis",
        lambda name: RedisResource(name=name),
    )
    dependencies.message_queue = await _activate(
        dependencies.message_queue,
        "message_queue",
        lambda name: MessageQueueResource(name=name),
    )
    dependencies.service_registry = await _activate(
        dependencies.service_registry,
        "service_registry",
        lambda name: ServiceRegistryResource(name=name),
    )
    dependencies.websocket_manager = await _activate(
        dependencies.websocket_manager,
        "websocket_manager",
        lambda name: WebSocketManagerResource(name=name),
    )


async def shutdown(app: FastAPI) -> None:
    """Clean up runtime resources on shutdown."""

    dependencies = getattr(app.state, "dependencies", None)
    if not isinstance(dependencies, AppDependencies):
        LOGGER.warning("Application shutdown invoked without configured dependencies")
        return

    await _deactivate(dependencies.websocket_manager)
    await _deactivate(dependencies.service_registry)
    await _deactivate(dependencies.message_queue)
    await _deactivate(dependencies.redis)
    await _deactivate(dependencies.database)


def register_event_handlers(app: FastAPI) -> None:
    """Register startup and shutdown handlers on the application instance."""

    @app.on_event("startup")
    async def _on_startup() -> None:  # pragma: no cover - FastAPI wiring
        await startup(app)

    @app.on_event("shutdown")
    async def _on_shutdown() -> None:  # pragma: no cover - FastAPI wiring
        await shutdown(app)
