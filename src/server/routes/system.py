"""System-level routes for the FastAPI backend."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone

from anyio import to_thread
from fastapi import APIRouter, HTTPException, Query, Request, status

from ..documentation import ServiceDocsAggregator
from ..logs import LogQuery, LogReader

router = APIRouter(prefix="/system", tags=["system"])


@router.get("/info", summary="Return application metadata")
async def system_info(request: Request) -> dict:
    settings = request.app.state.settings
    risk_defaults = asdict(settings.risk_defaults)
    risk_defaults["leverage_overrides"] = settings.risk_defaults.leverage_overrides()

    return {
        "name": settings.app_name,
        "version": settings.version,
        "debug": settings.debug,
        "docs_url": settings.docs_url,
        "redoc_url": settings.redoc_url,
        "openapi_url": settings.openapi_url,
        "request_id": getattr(request.state, "request_id", None),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "risk_defaults": risk_defaults,
    }


@router.get("/services", summary="List downstream services and their documentation status")
async def list_services(request: Request) -> dict:
    settings = request.app.state.settings
    headers = None
    if settings.service_docs_auth_header_name and settings.service_docs_auth_header_value:
        headers = {
            settings.service_docs_auth_header_name: settings.service_docs_auth_header_value
        }
    aggregator = ServiceDocsAggregator(
        settings.service_docs,
        timeout=settings.docs_request_timeout,
        headers=headers,
    )
    results = await aggregator.collect(include_spec=False)
    return {"services": [result.to_summary() for result in results]}


@router.get("/logs", summary="Query application log entries")
async def read_logs(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=500),
    levels: list[str] = Query(default_factory=list, alias="level"),
    start: datetime | None = Query(None),
    end: datetime | None = Query(None),
    search: str | None = Query(None, min_length=1, max_length=200),
) -> dict:
    resources = getattr(request.app.state, "resources", None)
    logging_config = getattr(resources, "logging_config", None)
    if logging_config is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Logging is not configured",
        )

    if start and end and end < start:
        start, end = end, start

    log_path = logging_config.resolve_log_path()
    reader = LogReader(log_path)
    query = LogQuery(
        page=page,
        page_size=page_size,
        levels=tuple(levels),
        start=start,
        end=end,
        search=search,
    )
    result = await to_thread.run_sync(reader.fetch, query)
    entries = [entry.to_dict() for entry in result.entries]
    latest_sequence = result.entries[0].sequence if result.entries else None

    return {
        "entries": entries,
        "pagination": {
            "page": result.page,
            "page_size": result.page_size,
            "total": result.total,
            "has_next": result.has_next,
        },
        "available_levels": list(result.available_levels),
        "filters": {
            "levels": [level.upper() for level in levels],
            "start": start.isoformat() if start else None,
            "end": end.isoformat() if end else None,
            "search": search.strip() if search else None,
        },
        "source": {
            "path": str(result.source_path),
            "updated_at": result.source_updated_at.isoformat()
            if result.source_updated_at
            else None,
        },
        "generated_at": result.generated_at.isoformat(),
        "latest_sequence": latest_sequence,
    }


@router.get("/logs/stream", summary="Long-poll for incremental log entries")
async def stream_logs(
    request: Request,
    after_sequence: int | None = Query(None, ge=0),
    after: datetime | None = Query(None),
    limit: int = Query(100, ge=1, le=500),
    levels: list[str] = Query(default_factory=list, alias="level"),
    start: datetime | None = Query(None),
    end: datetime | None = Query(None),
    search: str | None = Query(None, min_length=1, max_length=200),
) -> dict:
    resources = getattr(request.app.state, "resources", None)
    logging_config = getattr(resources, "logging_config", None)
    if logging_config is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Logging is not configured",
        )

    if start and end and end < start:
        start, end = end, start

    log_path = logging_config.resolve_log_path()
    reader = LogReader(log_path)
    query = LogQuery(
        page=1,
        page_size=limit,
        levels=tuple(levels),
        start=start,
        end=end,
        search=search,
    )

    result = await to_thread.run_sync(
        reader.tail,
        query,
        after_sequence,
        after,
        limit,
    )

    return {
        "entries": [entry.to_dict() for entry in result.entries],
        "latest_sequence": result.latest_sequence,
        "has_more": result.has_more,
        "available_levels": list(result.available_levels),
        "filters": {
            "levels": [level.upper() for level in levels],
            "start": start.isoformat() if start else None,
            "end": end.isoformat() if end else None,
            "search": search.strip() if search else None,
        },
        "source": {
            "path": str(result.source_path),
            "updated_at": result.source_updated_at.isoformat()
            if result.source_updated_at
            else None,
        },
        "generated_at": result.generated_at.isoformat(),
    }
