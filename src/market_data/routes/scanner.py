"""Scanner API routes."""

from __future__ import annotations

import logging
from typing import Any, Mapping

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field

from src.market_data.service import MarketDataService

router = APIRouter(prefix="/market/scanner", tags=["market-data-scanner"])
LOGGER = logging.getLogger(__name__)


def _get_market_service(request: Request) -> MarketDataService | None:
    service = getattr(request.app.state, "market_data_service", None)
    return service


class ScannerRunRequest(BaseModel):
    """Request payload for running a scanner."""
    subscription: dict[str, Any] = Field(..., description="Scanner subscription parameters")
    filter_options: list[dict[str, Any]] | None = Field(default=None, description="Scanner filter options")


@router.get("/parameters")
async def get_scanner_parameters(request: Request) -> str:
    """Fetch scanner parameters from IB."""
    service = _get_market_service(request)
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Market data service unavailable",
        )
    
    try:
        return await service.get_scanner_parameters()
    except Exception as exc:
        LOGGER.exception("Failed to fetch scanner parameters")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )


@router.post("/run")
async def run_scanner(request: Request, payload: ScannerRunRequest) -> list[Any]:
    """Run a scanner subscription."""
    service = _get_market_service(request)
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Market data service unavailable",
        )
    
    try:
        return await service.run_scanner(payload.subscription, payload.filter_options)
    except Exception as exc:
        LOGGER.exception("Failed to run scanner")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )
