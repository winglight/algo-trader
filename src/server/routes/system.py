"""System-level routes for the FastAPI backend."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Request

from ..documentation import ServiceDocsAggregator

router = APIRouter(prefix="/system", tags=["system"])


@router.get("/info", summary="Return application metadata")
async def system_info(request: Request) -> dict:
    settings = request.app.state.settings
    return {
        "name": settings.app_name,
        "version": settings.version,
        "debug": settings.debug,
        "docs_url": settings.docs_url,
        "redoc_url": settings.redoc_url,
        "openapi_url": settings.openapi_url,
        "request_id": getattr(request.state, "request_id", None),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/services", summary="List downstream services and their documentation status")
async def list_services(request: Request) -> dict:
    settings = request.app.state.settings
    aggregator = ServiceDocsAggregator(
        settings.service_docs,
        timeout=settings.docs_request_timeout,
    )
    results = await aggregator.collect(include_spec=False)
    return {"services": [result.to_summary() for result in results]}
