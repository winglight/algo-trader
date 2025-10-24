"""ASGI entrypoint for running the news sentiment service."""

from __future__ import annotations

from fastapi import FastAPI

from .api import router


def create_app() -> FastAPI:
    """Create a FastAPI application with the news router mounted."""

    app = FastAPI(title="News Sentiment Service", version="0.1.0")
    app.include_router(router)
    return app


app = create_app()


__all__ = ["app", "create_app"]
