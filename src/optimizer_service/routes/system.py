"""System endpoints for optimizer service health checks."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Request

__all__ = ["router"]

router = APIRouter(tags=["optimizer-system"])


@router.get("/healthz", summary="Health check")
async def health(request: Request) -> dict[str, object]:
    redis_ready = True
    if getattr(request.app.state, "redis_manager", None) is not None:
        redis_ready = getattr(request.app.state, "redis_client", None) is not None

    dependencies: dict[str, bool] = {"redis": redis_ready}
    status = "ok" if all(dependencies.values()) else "degraded"

    return {
        "status": status,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "dependencies": dependencies,
    }
