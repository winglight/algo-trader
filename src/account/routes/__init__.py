"""Router registration for the Account service."""

from __future__ import annotations

from fastapi import FastAPI

from .account import router as account_router
from .system import router as system_router
from .options import router as options_router

__all__ = ["include_routes"]


def include_routes(app: FastAPI) -> None:
    """Register all routers with the FastAPI application."""

    app.include_router(account_router)
    app.include_router(system_router)
    app.include_router(options_router)
