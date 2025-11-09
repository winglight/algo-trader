"""Market data endpoints exposed by the backtest service."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from ..market import BacktestMarketManager, resolve_run_window
from ..models import BacktestRun
from .backtests import get_backtest_service_dependency

router = APIRouter(prefix="/api/backtests/{run_id}/market", tags=["backtest-market-data"])


class PlaybackRequest(BaseModel):
    symbols: list[str] | None = Field(default=None, description="Symbols to replay")
    timeframe: str | None = Field(default=None, description="Bar timeframe override")
    speed: float | None = Field(default=None, gt=0, description="Playback speed multiplier")
    reset: bool = Field(default=False, description="Reset the current playback queue")
    autostart: bool = Field(default=True, description="Start playback after scheduling")


class PlaybackStatus(BaseModel):
    run_id: str
    scheduled: int
    symbols: list[str]
    timeframe: str | None = None
    started: bool = False


def _get_manager(request: Request) -> BacktestMarketManager:
    manager = getattr(request.app.state, "market_manager", None)
    if manager is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Market data playback is not available",
        )
    return manager


def _serialise_bar(record: Mapping[str, Any]) -> dict[str, Any]:
    payload = dict(record)
    timestamp = payload.get("timestamp")
    if isinstance(timestamp, datetime):
        payload["timestamp"] = timestamp.astimezone(timezone.utc).isoformat()
    elif isinstance(timestamp, str):
        try:
            parsed = datetime.fromisoformat(timestamp)
        except ValueError:
            return payload
        payload["timestamp"] = parsed.astimezone(timezone.utc).isoformat()
    return payload


def _resolve_timeframe(manager: BacktestMarketManager, run_id: str, override: str | None) -> str | None:
    if isinstance(override, str) and override.strip():
        return override.strip()
    stored = manager.get_timeframe(run_id)
    if stored:
        return stored
    return getattr(manager.loader, "_default_timeframe", None)


@router.get("/klines")
async def get_historical_bars(
    request: Request,
    run_id: str,
    symbol: str = Query(..., min_length=1),
    timeframe: str | None = Query(default=None),
    start: datetime | None = Query(default=None),
    end: datetime | None = Query(default=None),
    service=Depends(get_backtest_service_dependency),
) -> dict[str, Any]:
    run: BacktestRun = await service.get_run(run_id)
    manager = _get_manager(request)

    try:
        window_start, window_end = resolve_run_window(run.config, start=start, end=end)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    bars = await manager.loader.load_klines(
        symbol,
        start=window_start,
        end=window_end,
        timeframe=timeframe,
    )
    items = [_serialise_bar(bar) for bar in bars]
    response = {
        "symbol": symbol,
        "timeframe": _resolve_timeframe(manager, run_id, timeframe),
        "count": len(items),
        "items": items,
        "start": window_start.astimezone(timezone.utc).isoformat(),
        "end": window_end.astimezone(timezone.utc).isoformat(),
    }
    if items:
        response["start"] = items[0]["timestamp"]
        response["end"] = items[-1]["timestamp"]
    return response


@router.get("/latest")
async def get_latest_bar(
    request: Request,
    run_id: str,
    symbol: str = Query(..., min_length=1),
    timeframe: str | None = Query(default=None),
    service=Depends(get_backtest_service_dependency),
) -> dict[str, Any]:
    run: BacktestRun = await service.get_run(run_id)
    manager = _get_manager(request)

    try:
        window_start, window_end = resolve_run_window(run.config)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    bars = await manager.loader.load_klines(
        symbol,
        start=window_start,
        end=window_end,
        timeframe=timeframe,
    )
    latest = _serialise_bar(bars[-1]) if bars else None
    return {
        "symbol": symbol,
        "timeframe": _resolve_timeframe(manager, run_id, timeframe),
        "latest": latest,
    }


@router.post("/subscriptions", response_model=PlaybackStatus)
async def start_playback(
    request: Request,
    run_id: str,
    payload: PlaybackRequest,
    service=Depends(get_backtest_service_dependency),
) -> PlaybackStatus:
    run: BacktestRun = await service.get_run(run_id)
    manager = _get_manager(request)

    scheduled = await manager.prepare_playback(
        run_id,
        run.config,
        symbols=payload.symbols,
        timeframe=payload.timeframe,
        speed=payload.speed,
        reset=payload.reset,
    )
    started = False
    if scheduled and payload.autostart:
        started = await manager.start(run_id)
    return PlaybackStatus(
        run_id=run_id,
        scheduled=scheduled,
        symbols=list(manager.get_symbols(run_id)),
        timeframe=_resolve_timeframe(manager, run_id, payload.timeframe),
        started=started,
    )


@router.post("/subscriptions/pause")
async def pause_playback(
    request: Request,
    run_id: str,
) -> dict[str, Any]:
    manager = _get_manager(request)
    if not await manager.pause(run_id):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="Playback is not running",
        )
    return {"run_id": run_id, "paused": True}


@router.post("/subscriptions/resume")
async def resume_playback(
    request: Request,
    run_id: str,
) -> dict[str, Any]:
    manager = _get_manager(request)
    if not await manager.resume(run_id):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="Playback is not paused",
        )
    return {"run_id": run_id, "resumed": True}


@router.delete("/subscriptions")
async def stop_playback(
    request: Request,
    run_id: str,
) -> dict[str, Any]:
    manager = _get_manager(request)
    stopped = await manager.stop(run_id)
    if not stopped:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail="Playback has not been initialised",
        )
    return {"run_id": run_id, "stopped": True}
