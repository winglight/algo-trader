"""Read APIs for market indicators calculated by the market data service."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request, status

from src.market_data.builtin_indicators import BUILTIN_INDICATOR_CATALOG
from ati_shared_sdk.common.market_data.timeframes import coerce_supported_bar_timeframe as _coerce_supported_bar_timeframe
from src.market_data.service import MarketDataService


router = APIRouter(prefix="/market/indicators", tags=["market-indicators"])


def _service(request: Request) -> MarketDataService:
    instance = getattr(request.app.state, "market_data_service", None)
    if not isinstance(instance, MarketDataService):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Market data streaming service unavailable",
        )
    return instance


@router.get("/catalog")
async def indicator_catalog() -> dict:
    return dict(BUILTIN_INDICATOR_CATALOG)


@router.get("/snapshot")
async def indicator_snapshot(
    request: Request,
    symbol: str = Query(..., min_length=1),
    timeframe: str = Query("1m", min_length=1),
) -> dict:
    normalized = _coerce_supported_bar_timeframe(timeframe)
    if not normalized:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported timeframe: {timeframe}",
        )
    return dict(_service(request).get_builtin_indicator_snapshot(symbol, normalized))


__all__ = ["router"]
