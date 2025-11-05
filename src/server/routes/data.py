"""Market data catalog and backfill routes."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import re
from typing import Any, Awaitable

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..market_data import (
    BackfillJobNotFound,
    BackfillManager,
    CatalogEntry,
    MarketDataCatalog,
    MarketDataServiceClient,
)
from ..security import AuthenticatedUser, get_current_user

router = APIRouter(prefix="/data/market", tags=["market-data"])


_ENTITLEMENT_SAFE_ROOTS = ("MNQ", "MES", "M2K", "MYM", "ES", "NQ")

# 指数期货根符号集合（包含微型与常规合约），用于有效期起始日期对齐
_INDEX_FUTURE_ROOTS: tuple[str, ...] = (
    "ES",
    "MES",
    "NQ",
    "MNQ",
    "YM",
    "MYM",
    "RTY",
    "M2K",
)


def _is_index_future_symbol(symbol: str) -> bool:
    token = (symbol or "").strip().upper()
    if not token:
        return False
    if token.startswith("FUT:"):
        token = token[4:]
    root = re.sub(r"\d+.*", "", token)
    return root in _INDEX_FUTURE_ROOTS


def _quarter_month_start(now: datetime) -> datetime:
    """返回与 ``now`` 对应的当前季度合约月份的月初（UTC）。

    例如：
    - 3/6/9/12 月：取该月 1 日 00:00:00Z；
    - 其他月份：回退到最近的季度月（1-3 -> 12/3；4-5 -> 3；7-8 -> 6；10-11 -> 9）。
    该策略满足“同一个月份即可”的实测要求，并确保 start <= end。
    """
    month = now.month
    year = now.year
    if month in (3, 6, 9, 12):
        return datetime(year, month, 1, tzinfo=timezone.utc)
    if month in (1, 2):  # 回退到上一年 12 月
        return datetime(year - 1, 12, 1, tzinfo=timezone.utc)
    if month in (4, 5):
        return datetime(year, 3, 1, tzinfo=timezone.utc)
    if month in (7, 8):
        return datetime(year, 6, 1, tzinfo=timezone.utc)
    # 10-11
    return datetime(year, 9, 1, tzinfo=timezone.utc)


class BackfillRequest(BaseModel):
    symbol: str = Field(..., min_length=1, description="Symbol identifier")
    data_type: str = Field(..., min_length=1, description="Type of market data")
    start: datetime = Field(..., description="Inclusive start timestamp")
    end: datetime = Field(..., description="Inclusive end timestamp")
    metadata: dict[str, Any] | None = Field(
        None, description="Optional backfill configuration metadata"
    )


class BackfillHistoryRequest(BaseModel):
    symbol: str = Field(..., min_length=1, description="Symbol identifier")
    sec_type: str | None = Field(
        None, description="Optional security type used to determine the window"
    )
    timeframe: str | None = Field(
        None, description="Historical bar timeframe (defaults to bar_1s)"
    )


def _get_catalog(request: Request) -> MarketDataCatalog:
    catalog = getattr(request.app.state, "market_data_catalog", None)
    if catalog is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Market data catalog not configured",
        )
    return catalog


def _get_manager(request: Request) -> BackfillManager:
    manager = getattr(request.app.state, "backfill_manager", None)
    if manager is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Backfill manager not configured",
        )
    return manager


def _get_market_data_client(request: Request) -> MarketDataServiceClient:
    client = getattr(request.app.state, "market_data_client", None)
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Market data service client not configured",
        )
    return client


def _normalise_symbol(value: str | None) -> str | None:
    if not value:
        return None
    stripped = value.strip()
    return stripped or None


def _symbol_root(value: str) -> str:
    return re.sub(r"\d+.*", "", value.upper())


def _resolve_preferred_symbol(
    entries: list[CatalogEntry], configured: str | None
) -> str | None:
    preferred = _normalise_symbol(configured)
    if preferred:
        return preferred

    seen: set[str] = set()
    ordered: list[str] = []
    for entry in entries:
        symbol = _normalise_symbol(getattr(entry, "symbol", None))
        if not symbol or symbol in seen:
            continue
        seen.add(symbol)
        ordered.append(symbol)

    if not ordered:
        return None

    for root in _ENTITLEMENT_SAFE_ROOTS:
        for symbol in ordered:
            if _symbol_root(symbol) == root:
                return symbol

    return ordered[0]


@router.get("/ranges", summary="List available market data ranges")
async def list_ranges(
    request: Request,
    data_type: str | None = Query(None, description="Filter by data type"),
    symbol: str | None = Query(None, description="Filter by symbol"),
    refresh: bool = Query(False, description="Force a catalog refresh"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    catalog = _get_catalog(request)
    entries = await catalog.list_entries(
        data_type=data_type,
        symbol=symbol,
        refresh=refresh,
    )
    preferred_symbol = _resolve_preferred_symbol(
        entries, getattr(request.app.state, "market_data_preferred_symbol", None)
    )
    return {
        "items": [entry.to_dict() for entry in entries],
        "total": len(entries),
        "last_refreshed": catalog.last_refreshed.isoformat()
        if catalog.last_refreshed
        else None,
        "preferred_symbol": preferred_symbol,
    }


@router.post("/catalog/refresh", summary="Refresh the market data catalog")
async def refresh_catalog(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    catalog = _get_catalog(request)
    await catalog.refresh_catalog()
    entries = await catalog.list_entries()
    preferred_symbol = _resolve_preferred_symbol(
        entries, getattr(request.app.state, "market_data_preferred_symbol", None)
    )
    return {
        "items": [entry.to_dict() for entry in entries],
        "total": len(entries),
        "last_refreshed": catalog.last_refreshed.isoformat()
        if catalog.last_refreshed
        else None,
        "preferred_symbol": preferred_symbol,
    }


@router.post(
    "/backfill",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Enqueue a market data backfill job",
)
async def enqueue_backfill(
    request: Request,
    payload: BackfillRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    manager = _get_manager(request)
    job = await manager.enqueue_backfill(
        payload.symbol,
        payload.data_type,
        payload.start,
        payload.end,
        metadata=payload.metadata,
    )
    job_dict = job.to_dict()
    executed = False

    has_queue = getattr(manager, "has_queue", None)
    if isinstance(has_queue, bool):
        queue_configured = has_queue
    else:
        queue_configured = getattr(manager, "_queue", None) is not None

    if not queue_configured:
        client = _get_market_data_client(request)

        async def _run_job() -> None:
            await manager.run_backfill_job_with_service(job.id, client=client)

        _schedule_background_task(request, _run_job())

    return {"job": job_dict, "executed": executed}


_DERIVATIVE_SECURITY_TYPES = {"FUT", "FOP", "OPT", "IOPT"}


@router.post(
    "/backfill/history",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Request a historical market data backfill",
)
async def enqueue_history_backfill(
    request: Request,
    payload: BackfillHistoryRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> JSONResponse:
    manager = _get_manager(request)

    symbol = payload.symbol.strip()
    if not symbol:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="symbol must be provided",
        )

    timeframe = (payload.timeframe or "bar_1s").strip()
    if not timeframe.startswith("bar_"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only bar timeframes are supported for historical backfill",
        )

    sec_type = (payload.sec_type or "").upper() or None
    end = datetime.now(timezone.utc)

    # 指数期货：将起始时间对齐到当前季度合约月份的月初；
    # 其他衍生品仍沿用约 90 天窗口；现货/股票等沿用 10 年窗口。
    if sec_type is not None and sec_type in _DERIVATIVE_SECURITY_TYPES and _is_index_future_symbol(symbol):
        start = _quarter_month_start(end)
    else:
        window = (
            timedelta(days=90)
            if sec_type is not None and sec_type in _DERIVATIVE_SECURITY_TYPES
            else timedelta(days=365 * 10)
        )
        start = end - window

    job = await manager.enqueue_backfill(
        symbol,
        timeframe,
        start,
        end,
        metadata={"source": "ui-history"},
    )

    has_queue = getattr(manager, "has_queue", None)
    if isinstance(has_queue, bool):
        queue_configured = has_queue
    else:
        queue_configured = getattr(manager, "_queue", None) is not None

    executed = False
    job_dict = job.to_dict()
    status_code_value = status.HTTP_202_ACCEPTED

    if not queue_configured:
        client = _get_market_data_client(request)

        async def _run_job() -> None:
            await manager.run_backfill_job_with_service(job.id, client=client)

        _schedule_background_task(request, _run_job())

    response_payload = {"job": job_dict, "executed": executed}
    return JSONResponse(status_code=status_code_value, content=response_payload)


def _schedule_background_task(request: Request, coro: Awaitable[Any]) -> asyncio.Task[Any]:
    background_tasks = getattr(request.app.state, "background_tasks", None)
    if background_tasks is None:
        background_tasks = []
        request.app.state.background_tasks = background_tasks

    task = asyncio.create_task(coro)
    background_tasks.append(task)

    def _cleanup(completed: asyncio.Task[Any]) -> None:
        try:
            background_tasks.remove(completed)
        except ValueError:  # pragma: no cover - defensive cleanup
            pass

    task.add_done_callback(_cleanup)
    return task


@router.get("/backfill", summary="List market data backfill jobs")
async def list_backfill_jobs(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    manager = _get_manager(request)
    jobs = await manager.list_jobs()
    return {"items": [job.to_dict() for job in jobs], "total": len(jobs)}


@router.get("/backfill/{job_id}", summary="Get details for a backfill job")
async def get_backfill_job(
    job_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    manager = _get_manager(request)
    try:
        job = await manager.get_job(job_id)
    except BackfillJobNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Backfill job not found",
        ) from exc
    return job.to_dict()


@router.post("/backfill/{job_id}/run", summary="Execute a backfill job immediately")
async def run_backfill_job(
    job_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    manager = _get_manager(request)
    client = _get_market_data_client(request)
    try:
        job = await manager.run_backfill_job_with_service(job_id, client=client)
    except BackfillJobNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Backfill job not found",
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    return job.to_dict()

