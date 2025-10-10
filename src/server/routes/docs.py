"""Documentation aggregation routes."""

from __future__ import annotations

from fastapi import APIRouter, Request

from ..documentation import ServiceDocsAggregator

router = APIRouter(prefix="/system/docs", tags=["system"])


@router.get("/aggregate", summary="Aggregate downstream OpenAPI specifications")
async def aggregate_docs(request: Request) -> dict:
    settings = request.app.state.settings
    aggregator = ServiceDocsAggregator(
        settings.service_docs,
        timeout=settings.docs_request_timeout,
    )
    results = await aggregator.collect(include_spec=True)
    return {"services": [result.to_payload() for result in results]}
