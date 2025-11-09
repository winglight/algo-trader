"""Router registration for the backtest service."""

from __future__ import annotations

from fastapi import APIRouter

from .backtests import router as backtests_router
from .backtests import get_backtest_service_dependency
from .market_data import router as market_router
from .accounts import router as account_router
from .orders import router as orders_router

__all__ = ["router", "get_backtest_service_dependency"]


router = APIRouter()
router.include_router(backtests_router)
router.include_router(market_router)
router.include_router(account_router)
router.include_router(orders_router)
