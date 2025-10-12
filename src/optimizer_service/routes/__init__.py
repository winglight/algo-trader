"""Router registration for the optimizer service."""

from __future__ import annotations

from fastapi import FastAPI

from .optimize import compat_router as optimize_compat_router
from .optimize import router as optimize_router
from .strategies import router as strategies_router
from .system import router as system_router
from .tasks import router as tasks_router

__all__ = ["include_routes"]


def include_routes(app: FastAPI) -> None:
    """Attach all optimizer service routers to ``app``."""

    app.include_router(system_router)
    app.include_router(tasks_router)
    app.include_router(strategies_router)
    app.include_router(optimize_router)
    app.include_router(optimize_compat_router)
