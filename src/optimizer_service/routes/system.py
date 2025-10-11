"""System endpoints for optimizer service health checks."""

from __future__ import annotations

from fastapi import APIRouter, Request

__all__ = ["router"]

router = APIRouter(prefix="/optimizer/system", tags=["optimizer-system"])


@router.get("/health", summary="Liveness probe")
async def healthcheck() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/ready", summary="Readiness probe")
async def readiness(request: Request) -> dict[str, object]:
    redis_ready = True
    if getattr(request.app.state, "redis_manager", None) is not None:
        redis_ready = getattr(request.app.state, "redis_client", None) is not None

    return {
        "status": "ready" if redis_ready else "degraded",
        "dependencies": {
            "redis": redis_ready,
        },
    }
