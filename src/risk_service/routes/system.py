"""System endpoints for health and readiness probes."""

from __future__ import annotations

from fastapi import APIRouter, Request

__all__ = ["router"]

router = APIRouter(prefix="/risk/system", tags=["system"])


@router.get("/health", summary="Liveness probe")
async def healthcheck() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/ready", summary="Readiness probe")
async def readiness(request: Request) -> dict[str, object]:
    resources = getattr(request.app.state, "resources", None)

    redis_ready = True
    if resources and resources.redis_manager is not None:
        redis_ready = getattr(request.app.state, "redis_client", None) is not None

    status = "ready" if redis_ready else "degraded"

    return {
        "status": status,
        "dependencies": {
            "redis": redis_ready,
        },
    }
