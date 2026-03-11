"""System routes for the Market Data API service."""

from __future__ import annotations

from datetime import datetime, timezone

from typing import Any

from fastapi import APIRouter, Request

__all__ = ["router"]


router = APIRouter(tags=["system"])


@router.get("/healthz", summary="Health check")
async def health(request: Request) -> dict[str, object]:
    """Report readiness of the underlying storage components."""

    provider_ready = getattr(request.app.state, "market_data_provider", None) is not None
    indexer_ready = getattr(request.app.state, "market_data_indexer", None) is not None
    service = getattr(request.app.state, "market_data_service", None)
    ib_connected = _resolve_ib_connected(service)

    dependencies: dict[str, bool] = {
        "provider": provider_ready,
        "indexer": indexer_ready,
    }

    status = "ok" if all(dependencies.values()) else "degraded"

    return {
        "status": status,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "dependencies": dependencies,
        "upstream": {
            "ib_connected": ib_connected,
        },
    }


def _resolve_ib_connected(service: Any) -> bool:
    if service is None:
        return False

    client = getattr(service, "_ib_client", None)
    snapshot_fn = getattr(client, "connection_state_snapshot", None)
    if callable(snapshot_fn):
        try:
            snapshot = snapshot_fn()
        except Exception:
            return False
        if isinstance(snapshot, dict):
            return bool(snapshot.get("connected"))
        return False

    supervisor = getattr(service, "_ib_supervisor", None)
    status_fn = getattr(supervisor, "status", None)
    if callable(status_fn):
        try:
            snapshot = status_fn()
        except Exception:
            return False
        if isinstance(snapshot, dict):
            return bool(snapshot.get("connected"))

    return False
