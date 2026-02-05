"""Routes exposing service monitoring and restart controls."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Request, status

from src.server.services import (
    RestartError,
    RestartResult,
    ServiceController,
    ServiceHealthChecker,
    ServiceNotFoundError,
)

router = APIRouter(prefix="/services", tags=["services"])
LOGGER = logging.getLogger(__name__)


def _get_health_checker(request: Request) -> ServiceHealthChecker:
    checker = getattr(request.app.state, "service_health_checker", None)
    if checker is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service health checker not configured",
        )
    return checker


def _get_controller(request: Request) -> ServiceController:
    controller = getattr(request.app.state, "service_controller", None)
    if controller is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service controller not configured",
        )
    return controller


@router.get("", summary="List managed services and their health status")
async def list_service_statuses(request: Request) -> dict[str, object]:
    checker = _get_health_checker(request)

    cache = getattr(request.app.state, "service_status_cache", None)
    cache_lock = getattr(request.app.state, "service_status_cache_lock", None)
    refresh_interval = getattr(
        request.app.state,
        "service_status_refresh_interval",
        None,
    )

    services_payload: list[dict[str, object]]
    cache_status = "unknown"
    cache_error: str | None = None
    updated_at: datetime | None = None
    next_refresh_at: datetime | None = None
    interval_value: float | None = None

    if cache is None or cache_lock is None:
        statuses = await checker.check_all()
        services_payload = [status.to_dict() for status in statuses]
        now = datetime.now(timezone.utc)
        updated_at = now
        interval_value = float(refresh_interval) if refresh_interval is not None else None
        if interval_value:
            next_refresh_at = now + timedelta(seconds=interval_value)
        cache_status = "disabled"
    else:
        async with cache_lock:
            cached_services = list(cache.get("services", []))
            services_payload = cached_services
            cache_status = str(cache.get("status", "unknown"))
            cache_error = cache.get("error")
            updated_raw = cache.get("updated_at")
            if isinstance(updated_raw, datetime):
                updated_at = updated_raw
            next_raw = cache.get("next_refresh_at")
            if isinstance(next_raw, datetime):
                next_refresh_at = next_raw
            interval_raw = cache.get("refresh_interval")
            if isinstance(interval_raw, (int, float)):
                interval_value = float(interval_raw)

        if not services_payload and cache_status in {"cold", "error"}:
            statuses = await checker.check_all()
            services_payload = [status.to_dict() for status in statuses]
            now = datetime.now(timezone.utc)
            updated_at = now
            interval_value = interval_value or (
                float(refresh_interval) if refresh_interval is not None else None
            )
            next_refresh_at = (
                now + timedelta(seconds=interval_value)
                if interval_value and interval_value > 0
                else None
            )
            if cache_lock is not None and cache is not None:
                async with cache_lock:
                    cache["services"] = services_payload
                    cache["updated_at"] = updated_at
                    cache["next_refresh_at"] = next_refresh_at
                    cache["status"] = "ready"
                    cache["error"] = None
                    if interval_value is not None:
                        cache["refresh_interval"] = interval_value
            cache_status = "ready"
            cache_error = None

    now = datetime.now(timezone.utc)
    next_refresh_in: float | None = None
    if isinstance(next_refresh_at, datetime):
        next_refresh_in = max(0.0, (next_refresh_at - now).total_seconds())
    elif interval_value is not None and interval_value > 0:
        next_refresh_in = interval_value

    payload: dict[str, object] = {
        "services": services_payload,
        "cache": {
            "status": cache_status,
            "last_updated": updated_at.isoformat() if updated_at else None,
            "next_refresh_in": next_refresh_in,
            "refresh_interval": interval_value,
            "error": cache_error,
        },
    }
    return payload


def _restart_result_to_dict(result: RestartResult) -> dict[str, object]:
    payload = result.to_dict()
    succeeded = result.return_code == 0
    payload["succeeded"] = succeeded
    payload["status"] = "completed" if succeeded else "failed"
    if not payload.get("detail"):
        payload["detail"] = (
            "重启执行成功" if succeeded else f"重启失败（代码 {result.return_code}）"
        )
    return payload


async def _publish_restart_notification(
    request: Request,
    *,
    service_name: str,
    succeeded: bool,
    reason: str,
    error: str | None = None,
    source: str = "api:manual",
) -> None:
    manager = getattr(request.app.state, "notifications", None)
    if manager is None:
        return
    occurred_at = datetime.now(timezone.utc)
    status_text = "成功" if succeeded else "失败"
    message = (
        f"{service_name} 服务触发重启，结果：{status_text}。"
        f"时间：{occurred_at.isoformat()}。原因：{reason}"
    )
    if error:
        message = f"{message}。错误：{error}"
    try:
        notification = await manager.push(
            message,
            level="warning" if not succeeded else "info",
            category="system",
            title="服务重启通知",
            metadata={
                "service": service_name,
                "status": "succeeded" if succeeded else "failed",
                "reason": reason,
                "error": error,
                "source": source,
                "timestamp": occurred_at.isoformat(),
            },
        )
        hub = getattr(request.app.state, "websocket_hub", None)
        if hub is not None:
            await hub.broadcast("notifications", notification.to_dict())
    except Exception:
        LOGGER.warning(
            "Failed to publish restart notification for service=%s",
            service_name,
            exc_info=True,
        )


@router.post(
    "/{service_name}/restart",
    summary="Restart a managed service",
    status_code=status.HTTP_202_ACCEPTED,
)
async def restart_service(request: Request, service_name: str) -> dict[str, object]:
    controller = _get_controller(request)
    try:
        result = await controller.restart_service(service_name)
        await _publish_restart_notification(
            request,
            service_name=service_name,
            succeeded=result.return_code == 0,
            reason="manual restart request",
            error=None if result.return_code == 0 else (result.stderr or result.detail),
            source="api:manual",
        )
    except ServiceNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Service '{service_name}' is not registered",
        ) from exc
    except RestartError as exc:
        await _publish_restart_notification(
            request,
            service_name=service_name,
            succeeded=False,
            reason="manual restart request",
            error=str(exc),
            source="api:manual",
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    return _restart_result_to_dict(result)


@router.post("/restart-all", summary="Restart all managed services with commands defined")
async def restart_all_services(request: Request) -> dict[str, object]:
    controller = _get_controller(request)
    results = await controller.restart_all()
    for result in results:
        await _publish_restart_notification(
            request,
            service_name=result.service.name,
            succeeded=result.return_code == 0,
            reason="manual restart-all request",
            error=None if result.return_code == 0 else (result.stderr or result.detail),
            source="api:manual-bulk",
        )
    payloads = [_restart_result_to_dict(result) for result in results]
    return {"results": payloads}
