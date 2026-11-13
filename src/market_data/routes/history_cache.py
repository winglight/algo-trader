"""History cache administration routes."""

from __future__ import annotations

from typing import Any, Mapping

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field

from src.market_data.history_cache import (
    HistoryCacheManager,
    HistoryCacheTarget,
    normalize_timeframe,
)

router = APIRouter(prefix="/market/history-cache", tags=["market-history-cache"])


class HistoryCacheTargetPayload(BaseModel):
    symbol: str = Field(..., min_length=1)
    timeframe: str = Field(..., min_length=1)
    source: str | None = None
    strategy_id: str | None = None
    subscription_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class HistoryCacheSyncRequest(BaseModel):
    owner_id: str = Field("market-data-client", min_length=1)
    remove_missing: bool = True
    wait_for_warm: bool = True
    targets: list[HistoryCacheTargetPayload] = Field(default_factory=list)


def _get_manager(request: Request) -> HistoryCacheManager:
    manager = getattr(request.app.state, "history_cache_manager", None)
    if manager is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="History cache manager unavailable",
        )
    return manager


@router.post("/sync")
async def sync_history_cache_targets(
    payload: HistoryCacheSyncRequest,
    request: Request,
) -> Mapping[str, Any]:
    targets: list[HistoryCacheTarget] = []
    for item in payload.targets:
        timeframe = normalize_timeframe(item.timeframe)
        if timeframe is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Unsupported timeframe: {item.timeframe}",
            )
        targets.append(
            HistoryCacheTarget(
                symbol=item.symbol.strip().upper(),
                timeframe=timeframe,
                owner_id=payload.owner_id,
                source=item.source,
                strategy_id=item.strategy_id,
                subscription_id=item.subscription_id,
                metadata=item.metadata,
            )
        )
    return await _get_manager(request).sync_targets(
        targets,
        owner_id=payload.owner_id,
        remove_missing=payload.remove_missing,
        wait_for_warm=payload.wait_for_warm,
    )


@router.get("/status")
async def get_history_cache_status(request: Request) -> list[Mapping[str, Any]]:
    return await _get_manager(request).status()



from datetime import datetime
class HistoryCacheRepairRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=64)
    timeframes: list[str] = Field(min_length=1, max_length=6)
    start: datetime
    end: datetime


@router.post('/repair', status_code=202)
async def repair_history_cache(payload: HistoryCacheRepairRequest, request: Request):
    from src.market_data.history_repair import schedule_history_repair
    try:
        return await schedule_history_repair(_get_manager(request), **payload.model_dump())
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(503, detail=str(exc)) from exc


