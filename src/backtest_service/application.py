"""FastAPI application factory for backtest-service."""

from __future__ import annotations

from fastapi import FastAPI

from .api import router
from .config import load_settings
from .repository import BacktestRepository

APP_TITLE = "Backtest Service"
APP_VERSION = "0.1.0"



def create_app() -> FastAPI:
    settings = load_settings()

    app = FastAPI(
        title=APP_TITLE,
        version=APP_VERSION,
        docs_url="/docs",
        openapi_url="/openapi.json",
    )
    app.state.settings = settings
    app.state.repository = BacktestRepository(settings)
    app.include_router(router)
    return app


__all__ = ["create_app"]
