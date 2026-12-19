"""System endpoints for health and readiness probes."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Request

__all__ = ["router"]

router = APIRouter(tags=["system"])


@router.get("/healthz", summary="Health check")
async def health(request: Request) -> dict[str, object]:
    resources = getattr(request.app.state, "resources", None)

    redis_ready = True
    if resources and resources.redis_manager is not None:
        redis_ready = getattr(request.app.state, "redis_client", None) is not None

    dependencies: dict[str, bool] = {
        "redis": redis_ready,
    }

    status = "ok" if all(dependencies.values()) else "degraded"

    signals = getattr(request.app.state, "readiness_signals", None)
    if status == "ok" and signals is not None:
        signals.notify("service.ready", "risk")
        request.app.state.readiness_signals = None

    return {
        "status": status,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "dependencies": dependencies,
        "options_new_entry_enabled": getattr(getattr(request.app.state, "option_guardian", None), "new_entry_enabled", None),
        "options_guardian_workers_ready": bool(getattr(getattr(request.app.state, "option_guardian", None), "workers_ready", False)),
    }
