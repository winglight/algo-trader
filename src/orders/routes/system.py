"""System health routes for the Orders service."""


from datetime import datetime, timezone

from fastapi import APIRouter, Request

__all__ = ["router"]

router = APIRouter(tags=["system"])


@router.get("/healthz", summary="Health check")
async def health(request: Request) -> dict[str, object]:
    """Return overall orders service health information."""

    resources = getattr(request.app.state, "resources", None)

    redis_ready = True
    if resources and resources.redis_manager is not None:
        redis_ready = getattr(request.app.state, "redis_client", None) is not None

    database_ready = True
    if getattr(request.app.state, "database_engine", None) is None and (
        resources and resources.database_factory is not None and resources.repository is None
    ):
        database_ready = False

    dependencies: dict[str, bool] = {
        "redis": redis_ready,
        "database": database_ready,
    }

    status = "ok" if all(dependencies.values()) else "degraded"
    option_tasks = getattr(request.app.state, "option_dispatch_tasks", ())
    service = getattr(request.app.state, "order_service", None)

    signals = getattr(request.app.state, "readiness_signals", None)
    if status == "ok" and signals is not None:
        signals.notify("service.ready", "orders")
        request.app.state.readiness_signals = None

    return {
        "status": status,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "dependencies": dependencies,
        "active_submissions": getattr(service, "active_submissions", None),
        "options_dispatch_enabled": bool(getattr(request.app.state, "option_dispatch_enabled", False)),
        "options_dispatch_workers_ready": len(option_tasks) == 3 and all(
            not task.done() and not task.cancelling() for task in option_tasks),
    }
