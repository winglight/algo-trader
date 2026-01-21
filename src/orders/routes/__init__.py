"""Router registration for the Orders service."""

from __future__ import annotations

from fastapi import FastAPI

from .orders import router as orders_router
from .system import router as system_router
from .trade_logs import router as trade_logs_router

__all__ = ["include_routes"]


def include_routes(app: FastAPI) -> None:
    """Attach all routers to the provided FastAPI application."""

    app.include_router(orders_router)
    app.include_router(system_router)
    app.include_router(trade_logs_router)
