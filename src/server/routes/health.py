"""Health and readiness endpoints."""

from __future__ import annotations

from datetime import datetime, timezone
from importlib.util import find_spec

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import PlainTextResponse

if find_spec("ati_shared_sdk.shared.metrics") is not None:
    from ati_shared_sdk.shared.metrics import ObservabilityMetrics
elif find_spec("shared.metrics") is not None:  # pragma: no cover
    from ati_shared_sdk.shared.metrics import ObservabilityMetrics
else:  # pragma: no cover - fallback when executed within the src package
    from ati_shared_sdk.shared.metrics import ObservabilityMetrics

router = APIRouter(tags=["health"])


@router.get("/healthz", summary="Health check")
async def health(request: Request) -> dict[str, object]:
    """Return overall health information for the application."""

    redis_ready = hasattr(request.app.state, "redis_client")
    forwarder_status = getattr(request.app.state, "redis_forwarder_status", None)
    redis_forwarder_ready = (
        forwarder_status.connected
        if forwarder_status is not None
        else redis_ready
    )
    database_ready = hasattr(request.app.state, "database_engine")
    queues_ready = bool(getattr(request.app.state, "queues", {}))
    metrics_obj: ObservabilityMetrics | None = getattr(
        request.app.state, "metrics", None
    )

    dependencies: dict[str, object] = {
        "redis": redis_ready,
        "redis_pubsub_forwarder": redis_forwarder_ready,
        "database": database_ready,
        "queues": queues_ready,
    }

    if forwarder_status is not None:
        dependencies["redis_pubsub_forwarder_status"] = forwarder_status.snapshot()

    status = "ok" if all(
        value for value in dependencies.values() if isinstance(value, bool)
    ) else "degraded"

    return {
        "status": status,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "dependencies": dependencies,
        "metrics": metrics_obj.snapshot() if metrics_obj is not None else None,
    }


@router.get(
    "/metrics",
    summary="Prometheus metrics endpoint",
    response_class=PlainTextResponse,
)
async def metrics_endpoint(request: Request) -> PlainTextResponse:
    """Expose Prometheus metrics for scraping."""

    metrics_obj: ObservabilityMetrics | None = getattr(
        request.app.state, "metrics", None
    )
    if metrics_obj is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Metrics subsystem is not initialised",
        )
    payload = metrics_obj.render()
    return PlainTextResponse(payload, media_type=metrics_obj.content_type)
