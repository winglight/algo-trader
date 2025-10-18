"""System routes for the Market Data API service."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Request

__all__ = ["router"]


router = APIRouter(tags=["system"])


@router.get("/healthz", summary="Health check")
async def health(request: Request) -> dict[str, object]:
    """Report readiness of the underlying storage components."""

    provider_ready = getattr(request.app.state, "market_data_provider", None) is not None
    indexer_ready = getattr(request.app.state, "market_data_indexer", None) is not None

    dependencies: dict[str, bool] = {
        "provider": provider_ready,
        "indexer": indexer_ready,
    }

    status = "ok" if all(dependencies.values()) else "degraded"

    return {
        "status": status,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "dependencies": dependencies,
    }

