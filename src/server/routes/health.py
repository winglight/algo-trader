"""Health and readiness endpoints."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Request

router = APIRouter(tags=["health"])


@router.get("/health", summary="Health check")
async def health(request: Request) -> dict[str, object]:
    """Return overall health information for the application."""

    redis_ready = hasattr(request.app.state, "redis_client")
    database_ready = hasattr(request.app.state, "database_engine")
    queues_ready = bool(getattr(request.app.state, "queues", {}))

    return {
        "status": "ok",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "redis": redis_ready,
        "database": database_ready,
        "queues": queues_ready,
    }
