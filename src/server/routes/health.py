"""Health and readiness endpoints."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Request

router = APIRouter(tags=["health"])


@router.get("/healthz", summary="Health check")
async def health(request: Request) -> dict[str, object]:
    """Return overall health information for the application."""

    redis_ready = hasattr(request.app.state, "redis_client")
    database_ready = hasattr(request.app.state, "database_engine")
    queues_ready = bool(getattr(request.app.state, "queues", {}))

    dependencies: dict[str, object] = {
        "redis": redis_ready,
        "database": database_ready,
        "queues": queues_ready,
    }

    status = (
        "ok"
        if all(value for value in dependencies.values() if isinstance(value, bool))
        else "degraded"
    )

    return {
        "status": status,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "dependencies": dependencies,
    }
