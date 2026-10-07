"""Router registration for the Risk service."""

from __future__ import annotations

from fastapi import FastAPI

from .metrics import router as metrics_router
from .rules import router as rules_router
from .system import router as system_router
from .evaluation import router as evaluation_router
from .global_settings import router as global_router
from .exit_engine import router as exit_engine_router
from .spec import router as spec_router
from .perpetual import router as perpetual_router
from .exposure import router as exposure_router, dispatch_router as exposure_dispatch_router, activation_router
from .options_protection import router as protection_router
from .options_close_permits import router as close_permits_router
from .options_entry import router as entry_router, preparation_router

__all__ = ["include_routes"]


def include_routes(app: FastAPI) -> None:
    """Register all API routes on the application."""

    app.include_router(system_router)
    app.include_router(rules_router)
    app.include_router(evaluation_router)
    app.include_router(metrics_router)
    app.include_router(global_router)
    app.include_router(exit_engine_router)
    app.include_router(spec_router)
    app.include_router(perpetual_router)
    app.include_router(exposure_router)
    app.include_router(exposure_dispatch_router)
    app.include_router(activation_router)
    app.include_router(protection_router)
    app.include_router(close_permits_router)
    app.include_router(entry_router)
    app.include_router(preparation_router)
