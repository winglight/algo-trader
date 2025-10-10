"""Route registration helpers for the FastAPI application."""

from __future__ import annotations

from fastapi import FastAPI

from . import health

__all__ = ["include_routes"]


def include_routes(app: FastAPI) -> None:
    """Attach all routers to the application instance."""

    app.include_router(health.router)
