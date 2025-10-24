"""Application factory for running the AI Model Ops API standalone."""

from __future__ import annotations

from fastapi import FastAPI

from .api import router


def create_app() -> FastAPI:
    """Create a FastAPI application with the AI Model Ops router mounted."""

    app = FastAPI(title="AI Model Ops", version="0.1.0")
    app.include_router(router)
    return app


app = create_app()


__all__ = ["app", "create_app"]

