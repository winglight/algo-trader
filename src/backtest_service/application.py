"""FastAPI application factory for backtest-service."""

from __future__ import annotations

import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .api import router
from .config import load_settings
from .repository import BacktestRepository

APP_TITLE = "Backtest Service"
APP_VERSION = "0.1.0"



def create_app() -> FastAPI:
    settings = load_settings()
    logging.getLogger("src.risk.strategy_manager").setLevel(logging.ERROR)
    logging.getLogger("src.strategy.runner").setLevel(logging.ERROR)

    app = FastAPI(
        title=APP_TITLE,
        version=APP_VERSION,
        docs_url="/docs",
        openapi_url="/openapi.json",
    )
    app.state.settings = settings
    app.state.repository = BacktestRepository(settings)
    if settings.cors_enabled:
        allowed_origins = list(settings.cors_allow_origins)
        origin_regex = None
        if "*" in allowed_origins and settings.cors_allow_credentials:
            origin_regex = ".*"
            allowed_origins = []
        app.add_middleware(
            CORSMiddleware,
            allow_origins=allowed_origins,
            allow_origin_regex=origin_regex,
            allow_methods=list(settings.cors_allow_methods),
            allow_headers=list(settings.cors_allow_headers),
            allow_credentials=settings.cors_allow_credentials,
        )
    app.include_router(router)
    return app


__all__ = ["create_app"]
