"""System and health related endpoints for the Account service."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Request

__all__ = ["router"]

router = APIRouter(tags=["system"])


@router.get("/healthz", summary="Health check")
async def health(request: Request) -> dict[str, object]:
    """Report the service liveness and dependency readiness."""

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

    dependencies: dict[str, object] = {
        "redis": redis_ready,
        "database": database_ready,
        "queues": queue_metrics,
    }

    boolean_dependencies = [
        value for value in dependencies.values() if isinstance(value, bool)
    ]
    status = "ok" if all(boolean_dependencies) else "degraded"

    return {
        "status": status,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "dependencies": dependencies,
    }
