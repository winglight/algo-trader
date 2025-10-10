"""System and health related endpoints for the Account service."""

from __future__ import annotations

from fastapi import APIRouter, Request

__all__ = ["router"]

router = APIRouter(tags=["system"])


@router.get("/health", summary="Liveness probe")
async def healthcheck() -> dict[str, str]:
    """Return a simple liveness indicator."""

    return {"status": "ok"}


@router.get("/ready", summary="Readiness probe")
async def readiness(request: Request) -> dict[str, object]:
    """Report the readiness state of upstream dependencies."""

    resources = getattr(request.app.state, "resources", None)

    redis_ready = True
    if resources and resources.redis_manager is not None:
        redis_ready = getattr(request.app.state, "redis_client", None) is not None

    database_ready = True
    if resources and resources.database_factory is not None:
        database_ready = getattr(request.app.state, "database_engine", None) is not None

    queues = getattr(request.app.state, "queues", {})
    queue_metrics: dict[str, dict[str, int]] = {}
    for name, queue in queues.items():
        queue_metrics[name] = {
            "size": queue.size(),
            "inflight": queue.inflight(),
        }

    status = "ready" if redis_ready and database_ready else "degraded"

    return {
        "status": status,
        "dependencies": {
            "redis": redis_ready,
            "database": database_ready,
            "queues": queue_metrics,
        },
    }
