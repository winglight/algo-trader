"""System routes for the Market Data API service."""

from __future__ import annotations

from datetime import datetime, timezone

from typing import Any

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

__all__ = ["router"]


router = APIRouter(tags=["system"])


@router.get("/healthz", summary="Health check")
async def health(request: Request) -> JSONResponse:
    """Report readiness, including executable latest-price stream health."""

    service = getattr(request.app.state, "market_data_service", None)
    query_service = getattr(request.app.state, "market_data_query", None)
    # HistoricalDataProvider/LocalDataIndexer were removed from the active
    # runtime path when market data moved to MarketDataService +
    # HistoryCacheManager.  Keeping readiness tied to those legacy state
    # attributes made every production instance permanently return HTTP 503.
    provider_ready = service is not None
    indexer_ready = query_service is not None
    upstream = await _resolve_upstream_health(service)

    dependencies: dict[str, bool] = {
        "provider": provider_ready,
        "indexer": indexer_ready,
    }
    if upstream["ib_connection_required"]:
        dependencies["ib"] = upstream["ib_connected"]
    streams_healthy = upstream["stale_stream_count"] == 0
    dependencies["streams"] = streams_healthy
    executable_price_stale = any(
        isinstance(item, dict) and item.get("stream") == "latest_price"
        for item in upstream.get("stale_streams", [])
    )

    local_ready = bool(provider_ready and indexer_ready)
    status = "ok" if local_ready and all(dependencies.values()) else "degraded"
    signals = getattr(request.app.state, "readiness_signals", None)
    if status == "ok" and signals is not None:
        signals.notify("service.ready", "market-data")
        request.app.state.readiness_signals = None

    payload = {
        "status": status,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "dependencies": dependencies,
        "upstream": upstream,
    }
    if not streams_healthy:
        payload["stream_status"] = "degraded"
        payload["warnings"] = ["stale_streams_detected"]
    if executable_price_stale:
        payload["restart_required"] = True
    # The external watchdog owns container restarts.  A stale executable price
    # stream must therefore make the health endpoint fail while it persists.
    return JSONResponse(
        status_code=200 if local_ready and not executable_price_stale else 503,
        content=jsonable_encoder(payload),
    )


async def _resolve_upstream_health(service: Any) -> dict[str, Any]:
    if service is None:
        return {
            "ib_connected": False,
            "ib_connection_required": True,
            "active_subscription_count": 0,
            "stale_stream_count": 0,
            "stale_streams": [],
        }

    health_snapshot = getattr(service, "health_snapshot", None)
    if callable(health_snapshot):
        try:
            payload = await health_snapshot()
        except Exception:
            payload = None
        if isinstance(payload, dict):
            payload.setdefault("ib_connected", False)
            payload.setdefault("ib_connection_required", True)
            payload.setdefault("active_subscription_count", 0)
            payload.setdefault("stale_stream_count", 0)
            payload.setdefault("stale_streams", [])
            return payload

    client = getattr(service, "_ib_client", None)
    snapshot_fn = getattr(client, "connection_state_snapshot", None)
    if callable(snapshot_fn):
        try:
            snapshot = snapshot_fn()
        except Exception:
            snapshot = None
        if isinstance(snapshot, dict):
            return {
                "ib_connected": bool(snapshot.get("connected")),
                "ib_connection_required": True,
                "active_subscription_count": 0,
                "stale_stream_count": 0,
                "stale_streams": [],
            }

    supervisor = getattr(service, "_ib_supervisor", None)
    status_fn = getattr(supervisor, "status", None)
    if callable(status_fn):
        try:
            snapshot = status_fn()
        except Exception:
            snapshot = None
        if isinstance(snapshot, dict):
            return {
                "ib_connected": bool(snapshot.get("connected")),
                "ib_connection_required": True,
                "active_subscription_count": 0,
                "stale_stream_count": 0,
                "stale_streams": [],
            }

    return {
        "ib_connected": False,
        "ib_connection_required": True,
        "active_subscription_count": 0,
        "stale_stream_count": 0,
        "stale_streams": [],
    }
