"""Router registration for the Market Data API service."""

from __future__ import annotations

from fastapi import FastAPI

from src.market_data.financialjuice import FinancialJuiceFeed

from .market import router as market_router
from .scanner import router as scanner_router
from .subscription import router as subscription_router
from .history_cache import router as history_cache_router
from .indicators import router as indicators_router
from .system import router as system_router
from .options import router as options_router

__all__ = ["include_routes"]


def include_routes(app: FastAPI) -> None:
    """Attach all routers to the provided FastAPI application."""

    app.state.financialjuice_feed = FinancialJuiceFeed()
    app.include_router(market_router)
    app.include_router(scanner_router)
    app.include_router(subscription_router)
    app.include_router(history_cache_router)
    app.include_router(indicators_router)
    app.include_router(system_router)
    app.include_router(options_router)
