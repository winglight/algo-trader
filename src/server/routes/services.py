"""Routes exposing service monitoring and restart controls."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request, status
import httpx
from pydantic import BaseModel

from src.server.services import (
    RestartError,
    RestartResult,
    ServiceController,
    ServiceHealthChecker,
    ServiceNotFoundError,
)
from ati_shared_sdk.common.notification_localization import (
    attach_localized_content,
    build_service_restart_content,
)

router = APIRouter(prefix="/services", tags=["services"])
LOGGER = logging.getLogger(__name__)
_RESTART_NOTIFICATION_DEDUP_WINDOW_SECONDS = 2.0
_RESTART_NOTIFICATION_DEDUP_MAX_ITEMS = 256


class ServiceRestartRequestPayload(BaseModel):
    reason: str | None = None
    source: str | None = None


def _normalize_restart_reason(reason: str | None, *, default: str) -> str:
    if reason is None:
        return default
    text = str(reason).strip()
    return text or default


def _normalize_restart_source(source: str | None, *, default: str) -> str:
    if source is None:
        return default
    text = str(source).strip()
    return text or default


def _should_publish_restart_notification(
    request: Request,
    *,
    service_name: str,
    succeeded: bool,
    reason: str,
    error: str | None,
    source: str,
) -> bool:
    cache = getattr(request.app.state, "restart_notification_dedupe_cache", None)
    if not isinstance(cache, dict):
        cache = {}
        request.app.state.restart_notification_dedupe_cache = cache

    now = time.monotonic()
    signature = "|".join(
        (
            service_name.strip().lower(),
            "1" if succeeded else "0",
            reason.strip(),
            (error or "").strip(),
            source.strip(),
        )
    )
    last_seen = cache.get(signature)
    if isinstance(last_seen, (int, float)) and (now - float(last_seen)) < _RESTART_NOTIFICATION_DEDUP_WINDOW_SECONDS:
        return False
    cache[signature] = now

    if len(cache) > _RESTART_NOTIFICATION_DEDUP_MAX_ITEMS:
        cutoff = now - (_RESTART_NOTIFICATION_DEDUP_WINDOW_SECONDS * 10.0)
        stale_keys = [
            key
            for key, seen_at in cache.items()
            if not isinstance(seen_at, (int, float)) or float(seen_at) < cutoff
        ]
        for key in stale_keys:
            cache.pop(key, None)
    return True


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


def _get_watchdog_url(request: Request) -> str:
    settings = getattr(request.app.state, "settings", None)
    raw = getattr(settings, "service_watchdog_url", None)
    text = str(raw or "").strip()
    if not text:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service watchdog URL is not configured",
        )
    if "://" not in text:
        text = f"http://{text}"
    return text.rstrip("/")


async def _post_watchdog_action(
    request: Request,
    path: str,
    *,
    payload: dict[str, object] | None = None,
) -> dict[str, object]:
    settings = getattr(request.app.state, "settings", None)
    timeout = max(1.0, float(getattr(settings, "service_restart_timeout", 120.0)))
    url = f"{_get_watchdog_url(request)}{path}"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(url, json=payload or {})
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Service watchdog request failed: {exc}",
        ) from exc
    try:
        body = response.json()
    except ValueError:
        body = {"detail": response.text.strip()}
    if not isinstance(body, dict):
        body = {"detail": str(body)}
    if response.status_code >= 400:
        detail = body.get("detail") or body.get("error") or response.text.strip()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(detail or f"Service watchdog returned {response.status_code}"),
        )
    if "succeeded" in body and body["succeeded"] is not True and "results" not in body:
        raise HTTPException(status_code=503, detail=str(body.get("detail") or "Watchdog restart failed"))
    if "succeeded" not in body and "results" not in body:
        raise HTTPException(status_code=503, detail="Watchdog did not confirm the restart")
    return dict(body)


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
        services_payload = [status.to_dict(watchdog_available=bool(getattr(getattr(request.app.state, "settings", None), "service_watchdog_url", None))) for status in statuses]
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
            services_payload = [status.to_dict(watchdog_available=bool(getattr(getattr(request.app.state, "settings", None), "service_watchdog_url", None))) for status in statuses]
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
    if not _should_publish_restart_notification(
        request,
        service_name=service_name,
        succeeded=succeeded,
        reason=reason,
        error=error,
        source=source,
    ):
        return
    occurred_at = datetime.now(timezone.utc)
    localized_content = build_service_restart_content(
        service_name=service_name, succeeded=succeeded, occurred_at=occurred_at, reason=reason, error=error
    )
    try:
        notification = await manager.push(
            localized_content["zh"]["message"],
            level="warning" if not succeeded else "info",
            category="system",
            title="服务重启通知",
            metadata=attach_localized_content({
                "service": service_name,
                "status": "succeeded" if succeeded else "failed",
                "reason": reason,
                "error": error if not succeeded else None,
                "source": source,
                "timestamp": occurred_at.isoformat(),
            }, localized_content),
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
    payload_dict: dict[str, object] = {}
    try:
        payload_dict = await request.json()
    except Exception:
        payload_dict = {}
    payload = ServiceRestartRequestPayload.model_validate(payload_dict or {})
    reason = _normalize_restart_reason(payload.reason, default="manual restart request")
    source = _normalize_restart_source(payload.source, default="api:manual")
    try:
        result = await _post_watchdog_action(
            request,
            f"/watchdog/actions/services/{quote(service_name, safe='')}/restart",
            payload={"reason": reason, "source": source},
        )
        succeeded = bool(result.get("succeeded"))
        await _publish_restart_notification(
            request,
            service_name=service_name,
            succeeded=succeeded,
            reason=reason,
            error=None if succeeded else str(result.get("detail") or ""),
            source=source,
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
            reason=reason,
            error=str(exc),
            source=source,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    return result


@router.post("/restart-all", summary="Restart all managed services with commands defined")
async def restart_all_services(request: Request) -> dict[str, object]:
    results_payload = await _post_watchdog_action(
        request,
        "/watchdog/actions/services/restart-all",
        payload={"reason": "manual restart-all request", "source": "api:manual-bulk"},
    )
    raw_results = results_payload.get("results")
    results = raw_results if isinstance(raw_results, list) else []
    for result in results:
        if not isinstance(result, dict):
            continue
        service_name = str(result.get("service") or result.get("name") or "")
        await _publish_restart_notification(
            request,
            service_name=service_name,
            succeeded=bool(result.get("succeeded")),
            reason="manual restart-all request",
            error=None if result.get("succeeded") else str(result.get("detail") or ""),
            source="api:manual-bulk",
        )
    return {"results": results}
