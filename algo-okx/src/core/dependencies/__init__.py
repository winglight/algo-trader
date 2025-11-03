"""Dependency container primitives for the OKX core backend."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import Request

__all__ = ["AppDependencies", "get_dependency_container"]


@dataclass
class AppDependencies:
    """Collection of lazily initialised runtime resources.

    The container mirrors the public services the application exposes via the
    FastAPI dependency system.  Tests can inject pre-configured instances by
    passing a populated :class:`AppDependencies` object to
    :func:`core.create_app`.
    """

    database: Any | None = None
    redis: Any | None = None
    message_queue: Any | None = None
    service_registry: Any | None = None
    websocket_manager: Any | None = None
    authenticator: Any | None = None
    role_authorizer: Any | None = None

    def as_dict(self) -> dict[str, Any | None]:
        """Return a shallow dictionary representation for diagnostics."""

        return {
            "database": self.database,
            "redis": self.redis,
            "message_queue": self.message_queue,
            "service_registry": self.service_registry,
            "websocket_manager": self.websocket_manager,
            "authenticator": self.authenticator,
            "role_authorizer": self.role_authorizer,
        }


def get_dependency_container(request: Request) -> AppDependencies:
    """Return the dependency container stored on the FastAPI application state."""

    container = getattr(request.app.state, "dependencies", None)
    if container is None:
        raise RuntimeError("Dependency container has not been initialised.")
    return container
