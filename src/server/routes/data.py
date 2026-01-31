"""Market data catalog and backfill routes."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shlex
import subprocess
import re
from typing import Any, Awaitable

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from src.ib.config import IBGatewaySettings
from src.server.market_data import (
    BackfillJobNotFound,
    BackfillManager,
    MarketDataCatalog,
    MarketDataServiceClient,
)
from src.server.security import AuthenticatedUser, get_current_user

router = APIRouter(prefix="/data/market", tags=["market-data"])


_ENTITLEMENT_SAFE_ROOTS = ("MNQ", "MES", "M2K", "MYM", "ES", "NQ")

# 指数期货根符号集合（包含微型与常规合约），用于有效期起始日期对齐
RUN_BACKFILL_SCRIPT = "scripts/data/run_backfill.py"
RUN_BACKFILL_MARKER = "run_backfill"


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
        None, description="Historical bar timeframe (defaults to bar_1m)"
    )
    start: datetime | None = Field(
        None, description="Optional start timestamp for run_backfill script"
    )
    end: datetime | None = Field(
        None, description="Optional end timestamp for run_backfill script"
    )
    ib_client_id: int | None = Field(
        None, description="IB client id for run_backfill script"
    )
    ib_client_id_fallbacks: list[int] | None = Field(
        None, description="IB client id fallbacks for run_backfill script"
    )


class CatalogScanRequest(BaseModel):
    symbol: str = Field(..., min_length=1, description="Symbol identifier")
    data_type: str = Field(..., min_length=1, description="Market data type")
    refresh: bool = Field(
        False,
        description="Force a catalog refresh for the requested symbol and data type",
    )


class QuickCatalogScanRequest(BaseModel):
    symbol: str = Field(..., min_length=1, description="Symbol identifier")
    data_type: str = Field(..., min_length=1, description="Market data type")
    refresh: bool = Field(
        False,
        description="Force a catalog refresh for the requested symbol and data type",
    )
    page: int = Field(1, ge=1, description="Page number")
    page_size: int = Field(50, ge=1, le=1000, description="Items per page")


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


def _resolve_preferred_symbol_from_symbols(
    symbols: list[str], configured: str | None
) -> str | None:
    preferred = _normalise_symbol(configured)
    if preferred:
        return preferred

    if not symbols:
        return None

    for root in _ENTITLEMENT_SAFE_ROOTS:
        for symbol in symbols:
            if _symbol_root(symbol) == root:
                return symbol

    return symbols[0]


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _format_timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _build_run_backfill_command(
    *,
    symbol: str,
    timeframe: str,
    start: datetime,
    end: datetime,
    ib_host: str,
    ib_port: int,
    ib_client_id: int,
    ib_client_id_fallbacks: list[int],
) -> list[str]:
    """Build run_backfill command for scripts/data/run_backfill.py."""

    fallback_value = ",".join(str(value) for value in ib_client_id_fallbacks)
    return [
        "python",
        RUN_BACKFILL_SCRIPT,
        "--direct-ib",
        "--ib-host",
        ib_host,
        "--ib-port",
        str(ib_port),
        "--symbol",
        symbol,
        "--timeframe",
        timeframe,
        "--start",
        _format_timestamp(start),
        "--end",
        _format_timestamp(end),
        "--ib-client-id",
        str(ib_client_id),
        "--ib-client-id-fallbacks",
        fallback_value,
        "--ib-historical-timeout",
        "180",
        "--ib-request-pause",
        "10",
        "--ib-sub-span-days",
        "3",
        "--ib-retry-attempts",
        "5",
        "--ib-retry-delay",
        "10",
        "--ib-retry-backoff",
        "2",
        "--skip-if-cached",
        "--max-span-days",
        "7",
    ]


def _launch_run_backfill(command: list[str], *, cwd: Path) -> subprocess.Popen[str]:
    """Spawn run_backfill command without blocking the request thread."""

    return subprocess.Popen(
        command,
        cwd=cwd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        text=True,
    )


@router.get("/catalog", summary="List market data directory hierarchy")
async def list_catalog_hierarchy(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    catalog = _get_catalog(request)
    snapshot = await catalog.list_directory()
    symbols = snapshot.get("symbols", [])
    preferred_symbol = _resolve_preferred_symbol_from_symbols(
        symbols, getattr(request.app.state, "market_data_preferred_symbol", None)
    )
    return {**snapshot, "preferred_symbol": preferred_symbol}


@router.post("/catalog/scan", summary="Quick scan for market data ranges")
async def scan_catalog_range(
    request: Request,
    payload: CatalogScanRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    catalog = _get_catalog(request)
    symbol = payload.symbol.strip()
    if not symbol:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="symbol must be provided",
        )
    if symbol.lower().startswith("symbol="):
        symbol = symbol.split("=", 1)[1]
    data_type = payload.data_type.strip()
    if not data_type:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="data_type must be provided",
        )

    is_dom = data_type.casefold() in {"dom", "dom_metrics"} or "dom" in data_type.casefold()
    await catalog.refresh_catalog_for(
        symbol,
        data_type,
        read_counts=not is_dom,
    )
    entries = await catalog.list_entries(
        data_type=data_type,
        symbol=symbol,
        refresh=False,
    )
    return {
        "items": [entry.to_dict() for entry in entries],
        "total": len(entries),
        "last_refreshed": catalog.last_refreshed.isoformat()
        if catalog.last_refreshed
        else None,
    }


@router.post("/catalog/quick-scan", summary="Fast scan for market data entries")
async def quick_scan_catalog_entries(
    request: Request,
    payload: QuickCatalogScanRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    catalog = _get_catalog(request)
    symbol = payload.symbol.strip()
    if not symbol:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="symbol must be provided",
        )
    if symbol.lower().startswith("symbol="):
        symbol = symbol.split("=", 1)[1]
    data_type = payload.data_type.strip()
    if not data_type:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="data_type must be provided",
        )

    if payload.refresh:
        is_dom = data_type.casefold() in {"dom", "dom_metrics"} or "dom" in data_type.casefold()
        await catalog.refresh_catalog_for(
            symbol,
            data_type,
            read_counts=False,
        )
    entries = await catalog.list_entries(
        data_type=data_type,
        symbol=symbol,
        refresh=False,
    )

    total = len(entries)
    
    # Calculate overall date range
    min_date = None
    max_date = None
    for entry in entries:
        if entry.start:
            if min_date is None or entry.start < min_date:
                min_date = entry.start
        if entry.end:
            if max_date is None or entry.end > max_date:
                max_date = entry.end
    
    # Pagination
    start_idx = (payload.page - 1) * payload.page_size
    end_idx = start_idx + payload.page_size
    paged_entries = entries[start_idx:end_idx]

    return {
        "entries": [
            {
                "symbol": entry.symbol,
                "data_type": entry.data_type,
                "start": entry.start.isoformat() if entry.start else None,
                "end": entry.end.isoformat() if entry.end else None,
                "path": str(entry.path),
                "size_bytes": entry.size_bytes,
                "updated_at": entry.updated_at.isoformat(),
            }
            for entry in paged_entries
        ],
        "total": total,
        "min_date": min_date.isoformat() if min_date else None,
        "max_date": max_date.isoformat() if max_date else None,
        "page": payload.page,
        "page_size": payload.page_size,
        "last_refreshed": catalog.last_refreshed.isoformat()
        if catalog.last_refreshed
        else None,
    }


@router.post("/catalog/refresh", summary="Refresh the market data directory")
async def refresh_catalog(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    catalog = _get_catalog(request)
    snapshot = await catalog.list_directory(refresh=True)
    symbols = snapshot.get("symbols", [])
    preferred_symbol = _resolve_preferred_symbol_from_symbols(
        symbols, getattr(request.app.state, "market_data_preferred_symbol", None)
    )
    return {**snapshot, "preferred_symbol": preferred_symbol}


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
    symbol = payload.symbol.strip()
    if not symbol:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="symbol must be provided",
        )

    timeframe = (payload.timeframe or "bar_1m").strip()
    if not timeframe.startswith("bar_"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only bar timeframes are supported for historical backfill",
        )

    end = _ensure_utc(payload.end or datetime.now(timezone.utc))
    start = _ensure_utc(payload.start or (end - timedelta(days=365)))
    if end <= start:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="end must be greater than start",
        )

    backfill_client_id = payload.ib_client_id if payload.ib_client_id is not None else 101
    fallback_ids = payload.ib_client_id_fallbacks
    if not fallback_ids:
        fallback_ids = list(range(backfill_client_id + 1, backfill_client_id + 6))

    settings = IBGatewaySettings.from_env()

    root_dir = Path(__file__).resolve().parents[3]
    script_path = root_dir / "scripts" / "data" / "run_backfill.py"
    if not script_path.exists():
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Backfill script not found: {script_path}",
        )

    command = _build_run_backfill_command(
        symbol=symbol,
        timeframe=timeframe,
        start=start,
        end=end,
        ib_host=settings.host,
        ib_port=settings.port,
        ib_client_id=backfill_client_id,
        ib_client_id_fallbacks=fallback_ids,
    )
    process = _launch_run_backfill(command, cwd=root_dir)
    response_payload = {
        "started": True,
        "pid": process.pid,
        "command": shlex.join(command),
        "script": RUN_BACKFILL_SCRIPT,
        "run_backfill": RUN_BACKFILL_MARKER,
    }
    return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=response_payload)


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
