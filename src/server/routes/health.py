"""Health and readiness endpoints."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Request

router = APIRouter(prefix="/health", tags=["health"])


@router.get("/live", summary="Liveness check")
async def live() -> dict[str, str]:
    """Return a simple liveness payload."""

    return {"status": "ok", "timestamp": datetime.now(timezone.utc).isoformat()}


@router.get("/ready", summary="Readiness check")
async def ready(request: Request) -> dict[str, bool]:
    """Expose readiness derived from the application state."""

    redis_ready = hasattr(request.app.state, "redis_client")
    database_ready = hasattr(request.app.state, "database_engine")
    queues_ready = bool(getattr(request.app.state, "queues", {}))

    return {
        "redis": redis_ready,
        "database": database_ready,
        "queues": queues_ready,
    }
