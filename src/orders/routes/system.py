"""System health routes for the Orders service."""

from __future__ import annotations

from fastapi import APIRouter, Request

__all__ = ["router"]

router = APIRouter(tags=["system"])


@router.get("/health", summary="Liveness probe")
async def healthcheck() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/ready", summary="Readiness probe")
async def readiness(request: Request) -> dict[str, object]:
    resources = getattr(request.app.state, "resources", None)

    redis_ready = True
    if resources and resources.redis_manager is not None:
        redis_ready = getattr(request.app.state, "redis_client", None) is not None

    database_ready = True
    if getattr(request.app.state, "database_engine", None) is None and (
        resources and resources.database_factory is not None and resources.repository is None
    ):
        database_ready = False

    status = "ready" if redis_ready and database_ready else "degraded"

    return {
        "status": status,
        "dependencies": {
            "redis": redis_ready,
            "database": database_ready,
        },
    }
