"""Endpoints exposing risk event history and performance metrics."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request, status

from src.risk_service.schemas import RiskEventModel, RiskPerformanceSummary

__all__ = ["router"]

router = APIRouter(prefix="/risk", tags=["metrics"])


def _get_service(request: Request):
    service = getattr(request.app.state, "risk_service", None)
    if service is None:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Risk service unavailable",
        )
    return service


@router.get("/events", summary="List recent risk events")
async def list_events(
    request: Request,
    limit: int | None = Query(None, ge=1, le=500, description="Maximum number of events to return"),
) -> dict[str, object]:
    service = _get_service(request)
    events = await service.list_recent_events(limit)
    return {"items": [RiskEventModel.from_domain(event) for event in events]}


@router.get("/metrics", summary="Retrieve aggregated performance metrics")
async def metrics_summary(request: Request) -> RiskPerformanceSummary:
    service = _get_service(request)
    snapshot = await service.performance_snapshot()
    payload = {
        "total_events": snapshot.total_events,
        "events_by_level": snapshot.events_by_level,
        "actions": snapshot.actions,
        "last_event_at": snapshot.last_event_at,
        "tracked_metrics": snapshot.tracked_metrics,
        "rules": {
            rule_id: {
                "id": rule_id,
                "events": metrics.event_count,
                "last_event_at": metrics.last_event_at,
                "levels": {level.value: count for level, count in metrics.level_counts.items()},
                "actions": {action.value: count for action, count in metrics.action_counts.items()},
                "metrics": dict(metrics.metric_totals),
            }
            for rule_id, metrics in snapshot.rule_metrics.items()
        },
    }
    health_metrics = service.service_health_metrics()
    if health_metrics:
        payload["service_health"] = health_metrics
    return RiskPerformanceSummary.from_snapshot(payload)
