"""System routes for the Market Data API service."""

from __future__ import annotations

from fastapi import APIRouter, Request

__all__ = ["router"]


router = APIRouter(prefix="/system", tags=["system"])


@router.get("/health", summary="Liveness probe")
async def healthcheck() -> dict[str, str]:
    """Return a simple liveness indicator."""

    return {"status": "ok"}


@router.get("/ready", summary="Readiness probe")
async def readiness(request: Request) -> dict[str, object]:
    """Report readiness of the underlying storage components."""

    provider_ready = getattr(request.app.state, "market_data_provider", None) is not None
    indexer_ready = getattr(request.app.state, "market_data_indexer", None) is not None

    status = "ready" if provider_ready else "degraded"

    return {
        "status": status,
        "dependencies": {
            "provider": provider_ready,
            "indexer": indexer_ready,
        },
    }

