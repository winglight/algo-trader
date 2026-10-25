"""Local licensing and onboarding routes."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable
from urllib.parse import quote
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from src.server.browser_sessions import AUTH_CACHE_HEADERS
from src.server.license import get_license_manager, screeners_access_allowed
from src.server.cloud_runtime_config import normalize_pnl_review_credit_estimate
from ati_shared_sdk.common.http_security import AuthenticatedUser, get_current_user

router = APIRouter(tags=["license"])
compat_router = APIRouter(prefix="/api", tags=["license"], include_in_schema=False)
LOGGER = logging.getLogger(__name__)


class OnboardingStartRequest(BaseModel):
    selected_plan_code: str | None = None
    selected_billing_interval: str | None = None
    return_url: str | None = None


class CheckoutRequest(BaseModel):
    activation_session_id: str | None = None
    plan_code: str | None = None
    billing_interval: str | None = None
    use_trial: bool = True


class OnboardingCompleteRequest(BaseModel):
    activation_session_id: str | None = None


class CloudLicenseSyncRequest(BaseModel):
    cloud_session_token: str = Field(..., min_length=1)
    cloud_runtime_token: str | None = None
    cloud_runtime_token_expires_at: str | None = None
    recovery_operation_id: str | None = Field(default=None, min_length=1, max_length=128)


class CloudBindRequestCreateRequest(BaseModel):
    local_origin: str = Field(..., min_length=1, max_length=2048)


class BillingIntervalRequest(BaseModel):
    billing_interval: str = Field(..., min_length=1, max_length=16)


class EulaAcceptRequest(BaseModel):
    agreed: bool = Field(...)
    version: str | None = Field(default=None, min_length=1, max_length=255)


class WaitingListRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    requested_plan_code: str | None = None
    note: str | None = None


class StripeSettingsRequest(BaseModel):
    mode: str | None = None
    test_publishable_key: str | None = None
    test_secret_configured: bool | None = None
    live_publishable_key: str | None = None
    live_secret_configured: bool | None = None
    webhook_configured: bool | None = None


class AdminGrantRequest(BaseModel):
    plan_code: str = Field(default="pro", min_length=1, max_length=64)
    billing_interval: str = Field(default="monthly", min_length=1, max_length=16)
    use_trial: bool = False


class AdminPlanUpdateRequest(BaseModel):
    trial_days: int | None = None
    allowed_services: list[str] | None = None
    monthly_price: int | None = None
    yearly_price: int | None = None
    annual_discount_percent: int | None = None


def _require_admin(user: AuthenticatedUser) -> None:
    if "admin" in user.roles:
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="admin role required",
    )


def _snapshot_payload(request: Request) -> dict[str, Any]:
    manager = get_license_manager(request)
    snapshot = manager.snapshot()
    screeners_enabled = screeners_access_allowed(request.app)
    return {
        **snapshot,
        "features": {
            "screeners": {
                "enabled": screeners_enabled,
                "visible": screeners_enabled,
            }
        },
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


async def publish_license_snapshot(
    request: Request,
    *,
    broadcast: bool = True,
) -> dict[str, Any]:
    payload = _snapshot_payload(request)
    redis_client = getattr(request.app.state, "redis_client", None)
    if redis_client is not None:
        try:
            await get_license_manager(request).cache_runtime_state(redis_client)
        except Exception:
            LOGGER.warning("Failed to refresh the Redis license lease cache", exc_info=True)
    hub = getattr(request.app.state, "websocket_hub", None)
    if broadcast and hub is not None:
        await hub.broadcast("license.snapshot", payload)
    return payload


async def _persist_cloud_credit_estimates(request: Request, summary: dict[str, Any]) -> None:
    repository = getattr(request.app.state, "cloud_runtime_config_repository", None)
    if repository is None:
        return
    estimates = summary.get("credit_estimates")
    raw_estimate = estimates.get("pnl_review") if isinstance(estimates, dict) else None
    estimate = normalize_pnl_review_credit_estimate(raw_estimate)
    try:
        await repository.save_pnl_review_credit_estimate(estimate)
    except Exception:
        LOGGER.warning("Failed to persist cloud credit estimates", exc_info=True)


LOCAL_RUNTIME_SERVICE_RECOVERY_ORDER: tuple[tuple[str, str], ...] = (
    ("broker_runner", "broker-runner"),
    ("market_data", "market-data"),
    ("account", "account"),
    ("orders", "orders"),
    ("risk", "risk"),
    ("screeners", "screeners"),
    ("audit", "audit"),
    ("strategy_spec", "strategy-spec"),
)

LOCAL_RUNTIME_SERVICE_HEALTH_URLS: dict[str, str] = {
    "broker-runner": "http://broker-runner-service:8115/readyz",
    "market-data": "http://market-data-service:8102/healthz",
    "account": "http://account-service:8100/healthz",
    "orders": "http://orders-service:8101/healthz",
    "risk": "http://risk-service:8103/healthz",
    "screeners": "http://screeners-service:8116/healthz",
    "audit": "http://audit-service:8109/healthz",
    "strategy-spec": "http://strategy-spec-service:8114/healthz",
}

RecoveryProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]
LICENSE_RECOVERY_TOPIC = "license.recovery"


def _watchdog_response_detail(body: Any, fallback_text: str = "") -> str | None:
    if not isinstance(body, dict):
        return fallback_text or None
    detail = body.get("detail")
    if detail:
        return str(detail)
    for key in ("stderr", "status", "error"):
        value = body.get(key)
        if value:
            return str(value)
    return fallback_text or None


def _runtime_service_health_url(request: Request | None, service_name: str) -> str:
    if request is not None:
        settings = getattr(request.app.state, "settings", None)
        for service in getattr(settings, "managed_services", ()) or ():
            normalized_name = str(getattr(service, "name", "") or "").strip().lower().replace("_", "-")
            health_url = str(getattr(service, "health_url", "") or "").strip()
            if normalized_name != service_name or not health_url:
                continue
            if service_name == "broker-runner" and health_url.endswith("/healthz"):
                return f"{health_url[:-len('/healthz')]}/readyz"
            return health_url
    return LOCAL_RUNTIME_SERVICE_HEALTH_URLS[service_name]


def _service_health_is_ready(service_name: str, response: httpx.Response, body: Any) -> bool:
    if not 200 <= response.status_code < 300 or not isinstance(body, dict):
        return False
    service_status = str(body.get("status") or "").strip().lower()
    if service_name == "broker-runner":
        connection = body.get("connection")
        return (
            service_status == "ready"
            and isinstance(connection, dict)
            and connection.get("connected") is True
        )
    if service_name == "market-data":
        dependencies = body.get("dependencies")
        upstream = body.get("upstream")
        if not isinstance(dependencies, dict) or not isinstance(upstream, dict):
            return False
        local_ready = dependencies.get("provider") is True and dependencies.get("indexer") is True
        broker_ready = (
            upstream.get("ib_connection_required") is not True
            or upstream.get("ib_connected") is True
        )
        return local_ready and broker_ready
    return service_status in {"ok", "healthy"}


async def _wait_for_runtime_service_ready(
    request: Request | None,
    service_name: str,
    *,
    timeout_seconds: float = 90.0,
) -> dict[str, Any]:
    health_url = _runtime_service_health_url(request, service_name)
    from src.server.dependency_events import wait_for_dependency
    resources = getattr(getattr(request,'app',None),'state',None)
    resources = getattr(resources,'resources',None)
    redis = getattr(resources,'redis_manager',None)
    signals = None
    if redis is not None:
        from ati_shared_sdk.common.change_signals import ChangeSignals
        signals = ChangeSignals(redis)
    last_detail = 'service readiness check has not completed'
    async def read():
        nonlocal last_detail
        async with httpx.AsyncClient(timeout=4.0) as client:
            response = await client.get(health_url)
        try:
            body = response.json()
        except ValueError:
            body = {'detail':response.text}
        last_detail = _watchdog_response_detail(body,response.text) or f'readiness status {response.status_code}'
        return response,body
    try:
        response,body = await wait_for_dependency(read,lambda pair:_service_health_is_ready(service_name,*pair),
            signals=signals,services={service_name,'broker-runner'},timeout=timeout_seconds)
        return dict(succeeded=True,health_url=health_url,health=body)
    except (TimeoutError,httpx.HTTPError) as exc:
        return dict(succeeded=False,reason='service_readiness_unavailable',detail=last_detail or str(exc),health_url=health_url)


async def _recover_local_runtime_services_after_cloud_sync(
    snapshot: dict[str, Any],
    *,
    request: Request | None = None,
    progress_callback: RecoveryProgressCallback | None = None,
) -> dict[str, Any] | None:
    allowed_services = {str(item).strip() for item in snapshot.get("allowed_services") or []}
    recovery_targets = [
        service_name
        for allowed_name, service_name in LOCAL_RUNTIME_SERVICE_RECOVERY_ORDER
        if allowed_name in allowed_services
    ]
    if not recovery_targets:
        return {
            "service": "local-runtime",
            "attempted": False,
            "reason": "no_allowed_runtime_services",
            "services": [],
        }
    watchdog_url = (os.environ.get("SERVICE_WATCHDOG_URL") or "").strip()
    if not watchdog_url:
        return {
            "service": "local-runtime",
            "attempted": False,
            "reason": "service_watchdog_url_missing",
            "services": [
                {"service": service_name, "attempted": False, "reason": "service_watchdog_url_missing"}
                for service_name in recovery_targets
            ],
        }
    payload = {
        "reason": "license_cloud_sync_completed",
        "source": "license.cloud.sync",
    }
    total = len(recovery_targets)
    completed = 0
    progress_lock = asyncio.Lock()

    async with httpx.AsyncClient(timeout=130.0) as client:
        async def recover_service(service_name: str) -> dict[str, Any]:
            nonlocal completed
            if progress_callback is not None:
                async with progress_lock:
                    completed_before_restart = completed
                await progress_callback(
                    {
                        "type": "progress",
                        "phase": "restarting",
                        "service": service_name,
                        "completed": completed_before_restart,
                        "total": total,
                        "progress": 10 + round(completed_before_restart / total * 85),
                    }
                )
            endpoint = f"{watchdog_url.rstrip('/')}/watchdog/actions/services/{quote(service_name, safe='')}/restart"
            try:
                response = await client.post(endpoint, json=payload)
            except httpx.HTTPError as exc:
                return {
                    "service": service_name,
                    "attempted": True,
                    "succeeded": False,
                    "reason": "watchdog_request_failed",
                    "detail": str(exc),
                }
            try:
                body = response.json()
            except ValueError:
                body = {"detail": response.text}
            succeeded = 200 <= response.status_code < 300
            result = {
                "service": service_name,
                "attempted": True,
                "succeeded": succeeded,
                "reason": None if succeeded else "watchdog_restart_failed",
                "detail": _watchdog_response_detail(body, response.text),
                "status_code": response.status_code,
                "watchdog": body,
            }
            if not succeeded:
                return result
            readiness = await _wait_for_runtime_service_ready(request, service_name)
            result["readiness"] = readiness
            if not readiness.get("succeeded"):
                result.update(
                    {
                        "succeeded": False,
                        "reason": readiness.get("reason"),
                        "detail": readiness.get("detail"),
                    }
                )
                return result
            if progress_callback is not None:
                async with progress_lock:
                    completed += 1
                    completed_after_ready = completed
                    await progress_callback(
                        {
                            "type": "progress",
                            "phase": "ready",
                            "service": service_name,
                            "completed": completed_after_ready,
                            "total": total,
                            "progress": 10 + round(completed_after_ready / total * 85),
                        }
                    )
            return result

        # Broker Runner is the only hard prerequisite, so attempt it first.
        # Afterwards start all other licensed services together; even when one
        # health check fails, every remaining container receives a restart.
        results_by_service: dict[str, dict[str, Any]] = {}
        if "broker-runner" in recovery_targets:
            broker_result = await recover_service("broker-runner")
            results_by_service["broker-runner"] = broker_result
        parallel_targets = [
            service_name
            for service_name in recovery_targets
            if service_name != "broker-runner"
        ]
        parallel_results = await asyncio.gather(
            *(recover_service(service_name) for service_name in parallel_targets)
        )
        results_by_service.update(
            (str(result["service"]), result) for result in parallel_results
        )

    results = [results_by_service[service_name] for service_name in recovery_targets]
    failed = [item for item in results if item.get("succeeded") is False]
    return {
        "service": "local-runtime",
        "attempted": True,
        "succeeded": not failed,
        "reason": None if not failed else "watchdog_restart_failed",
        "detail": "; ".join(
            f"{item.get('service')}: {item.get('detail') or item.get('reason') or 'restart failed'}"
            for item in failed
        )
        or None,
        "services": results,
    }


async def _recover_broker_runner_after_cloud_sync(snapshot: dict[str, Any]) -> dict[str, Any] | None:
    recovery = await _recover_local_runtime_services_after_cloud_sync(
        {**snapshot, "allowed_services": ["broker_runner"]}
    )
    if not recovery:
        return recovery
    services = recovery.get("services")
    if isinstance(services, list) and services:
        return services[0]
    return recovery


def _remember_license_recovery_event(
    request: Request,
    *,
    username: str,
    event: dict[str, Any],
) -> None:
    events = getattr(request.app.state, "license_recovery_events", None)
    if not isinstance(events, dict):
        events = {}
        request.app.state.license_recovery_events = events
    operation_id = str(event.get("operation_id") or "").strip()
    if not operation_id:
        return
    events[operation_id] = {"username": username, "event": dict(event)}
    while len(events) > 32:
        events.pop(next(iter(events)))


async def _publish_license_recovery_event(
    request: Request,
    *,
    username: str,
    operation_id: str,
    event: dict[str, Any],
) -> None:
    payload = {**event, "operation_id": operation_id}
    _remember_license_recovery_event(request, username=username, event=payload)
    hub = getattr(request.app.state, "websocket_hub", None)
    if hub is not None:
        await hub.broadcast(LICENSE_RECOVERY_TOPIC, payload)


async def _run_scheduled_license_recovery(
    request: Request,
    *,
    username: str,
    operation_id: str,
    snapshot: dict[str, Any],
) -> None:
    async def report_progress(event: dict[str, Any]) -> None:
        await _publish_license_recovery_event(
            request,
            username=username,
            operation_id=operation_id,
            event=event,
        )

    try:
        recovery = await _recover_local_runtime_services_after_cloud_sync(
            snapshot,
            request=request,
            progress_callback=report_progress,
        )
        final_snapshot = await publish_license_snapshot(request, broadcast=False)
        final_snapshot["runtime_recovery"] = {
            **dict(recovery or {}),
            "operation_id": operation_id,
            "status": "failed" if recovery and recovery.get("succeeded") is False else "ready",
        }
        hub = getattr(request.app.state, "websocket_hub", None)
        if hub is not None:
            await hub.broadcast("license.snapshot", final_snapshot)

        refresh_service_status = getattr(
            request.app.state,
            "refresh_service_status_cache",
            None,
        )
        if callable(refresh_service_status):
            try:
                refresh_result = refresh_service_status()
                if inspect.isawaitable(refresh_result):
                    await refresh_result
            except Exception:
                LOGGER.warning(
                    "Failed to push the final service status after license recovery",
                    exc_info=True,
                )

        if recovery and recovery.get("succeeded") is False:
            await report_progress(
                {
                    "type": "error",
                    "phase": "failed",
                    "progress": 100,
                    "detail": recovery.get("detail") or recovery.get("reason"),
                    "snapshot": final_snapshot,
                }
            )
            return
        await report_progress(
            {
                "type": "complete",
                "phase": "complete",
                "progress": 100,
                "snapshot": final_snapshot,
            }
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        LOGGER.exception("Scheduled Cloud license recovery failed")
        await report_progress(
            {
                "type": "error",
                "phase": "failed",
                "progress": 100,
                "detail": str(exc),
            }
        )


def _schedule_license_recovery(
    request: Request,
    *,
    username: str,
    operation_id: str,
    snapshot: dict[str, Any],
) -> None:
    tasks = getattr(request.app.state, "license_recovery_tasks", None)
    if not isinstance(tasks, set):
        tasks = set()
        request.app.state.license_recovery_tasks = tasks
    task = asyncio.create_task(
        _run_scheduled_license_recovery(
            request,
            username=username,
            operation_id=operation_id,
            snapshot=snapshot,
        ),
        name=f"license-recovery:{operation_id}",
    )
    tasks.add(task)
    task.add_done_callback(tasks.discard)


@router.get("/license/environment/current", summary="Return current local license state")
async def current_license_environment(request: Request) -> dict[str, Any]:
    return _snapshot_payload(request)


@compat_router.get(
    "/license/environment/current",
    summary="Return current local license state",
)
async def current_license_environment_compat(request: Request) -> dict[str, Any]:
    return await current_license_environment(request)


@router.get("/license/eula/current", summary="Return current EULA version and content")
async def get_current_eula(request: Request, response: Response) -> dict[str, Any]:
    manager = get_license_manager(request)
    try:
        user = await get_current_user(request) if request.headers.get("authorization") else None
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **AUTH_CACHE_HEADERS}
        raise
    result = dict(manager.get_current_eula())
    accepted = bool(user and manager.is_eula_accepted(user.username))
    result.update(accepted=accepted, accepted_version=result["version"] if accepted else None)
    response.headers["Cache-Control"] = "no-store"
    return result


@compat_router.get("/license/eula/current", summary="Return current EULA version and content")
async def get_current_eula_compat(request: Request, response: Response) -> dict[str, Any]:
    return await get_current_eula(request, response)


@router.post("/license/eula/accept", summary="Accept the current EULA")
async def accept_current_eula(
    payload: EulaAcceptRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    manager = get_license_manager(request)
    response.headers.update(AUTH_CACHE_HEADERS)
    try:
        if payload.version is not None:
            current_version = manager.get_current_eula()["version"]
            if payload.version != current_version:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "eula_version_changed",
                        "message": "The agreement has changed. Review the current version before accepting.",
                        "current_version": current_version,
                    },
                )
        result = dict(manager.accept_eula(
            username=user.username,
            agreed=payload.agreed,
            ip=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
        ))
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **AUTH_CACHE_HEADERS}
        raise
    accepted = manager.is_eula_accepted(user.username)
    result.update(accepted=accepted, accepted_version=result["version"] if accepted else None)
    return result


@compat_router.post("/license/eula/accept", summary="Accept the current EULA")
async def accept_current_eula_compat(
    payload: EulaAcceptRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    return await accept_current_eula(payload, request, response, user)


@router.post("/license/waiting-list", summary="Join the waiting list and queue notification email")
async def join_waiting_list(payload: WaitingListRequest, request: Request) -> dict[str, Any]:
    manager = get_license_manager(request)
    entry = manager.join_waiting_list(
        email=payload.email,
        requested_plan_code=payload.requested_plan_code,
        note=payload.note,
    )
    return {
        "entry": entry,
        "message": "waiting_list_joined",
        "notification_channel": "cloudflare_email",
    }


@compat_router.post("/license/waiting-list", summary="Join the waiting list and queue notification email")
async def join_waiting_list_compat(payload: WaitingListRequest, request: Request) -> dict[str, Any]:
    return await join_waiting_list(payload, request)


@router.post("/license/onboarding/start", summary="Start onboarding for the current environment")
async def start_onboarding(payload: OnboardingStartRequest, request: Request) -> dict[str, Any]:
    manager = get_license_manager(request)
    session = manager.start_onboarding(
        plan_code=payload.selected_plan_code,
        billing_interval=payload.selected_billing_interval,
        return_url=payload.return_url,
    )
    return {
        "activation_session_id": session["id"],
        "login_or_checkout_url": payload.return_url or "/onboarding",
        "session": session,
    }


@compat_router.post("/license/onboarding/start", summary="Start onboarding for the current environment")
async def start_onboarding_compat(payload: OnboardingStartRequest, request: Request) -> dict[str, Any]:
    return await start_onboarding(payload, request)


@router.get("/license/onboarding/{session_id}", summary="Fetch onboarding session state")
async def get_onboarding_session(session_id: str, request: Request) -> dict[str, Any]:
    manager = get_license_manager(request)
    session = manager.get_onboarding_session(session_id)
    return {
        "activation_session_id": session_id,
        "session": session,
        "license": manager.snapshot(),
    }


@compat_router.get("/license/onboarding/{session_id}", summary="Fetch onboarding session state")
async def get_onboarding_session_compat(session_id: str, request: Request) -> dict[str, Any]:
    return await get_onboarding_session(session_id, request)


@router.post("/license/onboarding/complete", summary="Complete onboarding and bind the current environment")
async def complete_onboarding(
    payload: OnboardingCompleteRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    manager = get_license_manager(request)
    manager.complete_onboarding(
        session_id=payload.activation_session_id,
        username=user.username,
    )
    return await publish_license_snapshot(request)


@compat_router.post("/license/onboarding/complete", summary="Complete onboarding and bind the current environment")
async def complete_onboarding_compat(
    payload: OnboardingCompleteRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    return await complete_onboarding(payload, request, user)


@router.post("/license/activate", summary="Activate the local environment")
async def activate_license(
    payload: OnboardingCompleteRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    return await complete_onboarding(payload, request, user)


@compat_router.post("/license/activate", summary="Activate the local environment")
async def activate_license_compat(
    payload: OnboardingCompleteRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    return await activate_license(payload, request, user)


@router.post("/license/cloud/sync", summary="Bind this environment to the cloud account and fetch runtime lease")
async def sync_cloud_license(
    payload: CloudLicenseSyncRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    manager = get_license_manager(request)
    await asyncio.to_thread(
        manager.sync_with_cloud,
        username=user.username,
        session_token=payload.cloud_session_token,
        runtime_access_token=payload.cloud_runtime_token,
        runtime_access_token_expires_at=payload.cloud_runtime_token_expires_at,
    )
    try:
        cloud_summary = await asyncio.to_thread(manager.fetch_cloud_account_summary)
    except Exception:
        cloud_summary = {"credit_estimates": {"pnl_review": None}}
    await _persist_cloud_credit_estimates(request, cloud_summary)
    snapshot = await publish_license_snapshot(request, broadcast=False)
    operation_id = payload.recovery_operation_id or f"recovery_{uuid4().hex}"
    snapshot["runtime_recovery"] = {
        "service": "local-runtime",
        "operation_id": operation_id,
        "status": "scheduled",
        "attempted": False,
        "succeeded": None,
        "services": [],
    }
    hub = getattr(request.app.state, "websocket_hub", None)
    if hub is not None:
        await hub.broadcast("license.snapshot", snapshot)
    scheduled_event = {
        "type": "progress",
        "phase": "license_ready",
        "progress": 10,
        "completed": 0,
        "total": 0,
        "snapshot": snapshot,
    }
    _remember_license_recovery_event(
        request,
        username=user.username,
        event={**scheduled_event, "operation_id": operation_id},
    )
    _schedule_license_recovery(
        request,
        username=user.username,
        operation_id=operation_id,
        snapshot=snapshot,
    )
    return snapshot


@compat_router.post("/license/cloud/sync", summary="Bind this environment to the cloud account and fetch runtime lease")
async def sync_cloud_license_compat(
    payload: CloudLicenseSyncRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    return await sync_cloud_license(payload, request, user)


@router.post("/license/cloud/bind-request", summary="Create a Cloud Studio local binding request")
async def create_cloud_bind_request(
    payload: CloudBindRequestCreateRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    """Keep the Gateway's service address on the local runtime network."""
    del user
    try:
        bind_request = get_license_manager(request).create_cloud_local_bind_request(
            local_origin=payload.local_origin,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    except ConnectionError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    studio_url = str(bind_request.get("studioUrl") or "").strip()
    if not studio_url:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="cloud_studio_url_missing")
    return {"studioUrl": studio_url, "expiresAt": bind_request.get("expiresAt")}


@compat_router.post("/license/cloud/bind-request", summary="Create a Cloud Studio local binding request")
async def create_cloud_bind_request_compat(
    payload: CloudBindRequestCreateRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    return await create_cloud_bind_request(payload, request, user)


@router.get("/license/cloud/account-summary", summary="Fetch current bound cloud account summary")
async def get_cloud_account_summary(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    manager = get_license_manager(request)
    try:
        # Opening the local user menu is an asynchronous cloud refresh point.
        # Refresh the runtime lease first so changed roles/entitlements are
        # visible immediately and publish_license_snapshot refreshes Redis TTL.
        manager.refresh_cloud_runtime_lease_for_account_summary()
        summary = await asyncio.to_thread(manager.fetch_cloud_account_summary)
        await _persist_cloud_credit_estimates(request, summary)
        summary["license_snapshot"] = await publish_license_snapshot(request)
        return summary
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ConnectionError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@compat_router.get("/license/cloud/account-summary", summary="Fetch current bound cloud account summary")
async def get_cloud_account_summary_compat(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    return await get_cloud_account_summary(request, user)


@router.post("/license/cloud/revalidate", summary="Revalidate current cloud local environment binding")
async def revalidate_cloud_license(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    manager = get_license_manager(request)
    try:
        manager.revalidate_cloud_binding()
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ConnectionError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    return await publish_license_snapshot(request)


@compat_router.post("/license/cloud/revalidate", summary="Revalidate current cloud local environment binding")
async def revalidate_cloud_license_compat(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    return await revalidate_cloud_license(request, user)


@router.post("/license/renew", summary="Renew the local runtime lease")
async def renew_license(request: Request) -> dict[str, Any]:
    manager = get_license_manager(request)
    manager.renew_runtime_lease()
    return await publish_license_snapshot(request)


@compat_router.post("/license/renew", summary="Renew the local runtime lease")
async def renew_license_compat(request: Request) -> dict[str, Any]:
    return await renew_license(request)


@router.post("/license/heartbeat", summary="Record a local license heartbeat")
async def heartbeat_license(request: Request) -> dict[str, Any]:
    manager = get_license_manager(request)
    state = manager.heartbeat_runtime_lease()
    payload = await publish_license_snapshot(request)
    return {"ok": True, "license": state, "snapshot": payload}


@compat_router.post("/license/heartbeat", summary="Record a local license heartbeat")
async def heartbeat_license_compat(request: Request) -> dict[str, Any]:
    return await heartbeat_license(request)


@router.post("/license/unbind", summary="Unbind the current local environment")
async def unbind_license(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    manager = get_license_manager(request)
    manager.unbind_cloud_environment()
    manager.revoke()
    await _persist_cloud_credit_estimates(
        request,
        {"credit_estimates": {"pnl_review": None}},
    )
    return await publish_license_snapshot(request)


@compat_router.post("/license/unbind", summary="Unbind the current local environment")
async def unbind_license_compat(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    return await unbind_license(request, user)


@router.get("/app/subscription", summary="Return current local subscription snapshot")
async def get_subscription(request: Request) -> dict[str, Any]:
    snapshot = _snapshot_payload(request)
    return {
        "subscription": snapshot.get("subscription"),
        "allowed_services": snapshot.get("allowed_services"),
        "service_policies": snapshot.get("service_policies"),
        "available_plans": snapshot.get("available_plans"),
        "license_state": snapshot.get("license_state"),
        "activation_required": snapshot.get("activation_required"),
        "environment_id": snapshot.get("environment_id"),
    }


@compat_router.get("/app/subscription", summary="Return current local subscription snapshot")
async def get_subscription_compat(request: Request) -> dict[str, Any]:
    return await get_subscription(request)


@router.post("/app/subscription/checkout", summary="Create or simulate checkout for the local subscription")
async def checkout_subscription(
    payload: CheckoutRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    manager = get_license_manager(request)
    if not manager.is_eula_accepted(user.username):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="eula_acceptance_required",
        )
    manager.apply_subscription(
        session_id=payload.activation_session_id,
        plan_code=payload.plan_code,
        billing_interval=payload.billing_interval,
        use_trial=payload.use_trial,
    )
    state = await publish_license_snapshot(request)
    return {
        "checkout_url": "/onboarding",
        "subscription": state.get("subscription"),
        "allowed_services": state.get("allowed_services"),
        "service_policies": state.get("service_policies"),
    }


@compat_router.post("/app/subscription/checkout", summary="Create or simulate checkout for the local subscription")
async def checkout_subscription_compat(
    payload: CheckoutRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    return await checkout_subscription(payload, request, user)


@router.post("/app/subscription/trial/request", summary="Start the default trial for the current plan")
async def request_trial(
    payload: CheckoutRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    manager = get_license_manager(request)
    if not manager.is_eula_accepted(user.username):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="eula_acceptance_required",
        )
    manager.apply_subscription(
        session_id=payload.activation_session_id,
        plan_code=payload.plan_code,
        billing_interval=payload.billing_interval,
        use_trial=True,
    )
    return await publish_license_snapshot(request)


@compat_router.post("/app/subscription/trial/request", summary="Start the default trial for the current plan")
async def request_trial_compat(
    payload: CheckoutRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    return await request_trial(payload, request, user)


@router.post("/app/subscription/change-billing-interval", summary="Change the current billing interval")
async def change_billing_interval(
    payload: BillingIntervalRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    manager = get_license_manager(request)
    snapshot = manager.snapshot()
    subscription = dict(snapshot.get("subscription") or {})
    plan_code = subscription.get("plan_code") or "pro"
    manager.apply_subscription(
        session_id=snapshot.get("activation_session_id"),
        plan_code=str(plan_code),
        billing_interval=payload.billing_interval,
        use_trial=subscription.get("status") == "trialing",
    )
    return await publish_license_snapshot(request)


@compat_router.post("/app/subscription/change-billing-interval", summary="Change the current billing interval")
async def change_billing_interval_compat(
    payload: BillingIntervalRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    return await change_billing_interval(payload, request, user)


@router.get("/admin/license/overview", summary="Return admin subscription and license overview")
async def admin_license_overview(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    _require_admin(user)
    return get_license_manager(request).admin_snapshot()


@compat_router.get("/admin/license/overview", summary="Return admin subscription and license overview")
async def admin_license_overview_compat(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    return await admin_license_overview(request, user)


@router.post("/admin/users/current/grant-license", summary="Grant or update the current environment license")
async def admin_grant_current_license(
    payload: AdminGrantRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    _require_admin(user)
    get_license_manager(request).admin_grant_license(
        plan_code=payload.plan_code,
        billing_interval=payload.billing_interval,
        use_trial=payload.use_trial,
    )
    return await publish_license_snapshot(request)


@compat_router.post("/admin/users/current/grant-license", summary="Grant or update the current environment license")
async def admin_grant_current_license_compat(
    payload: AdminGrantRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    return await admin_grant_current_license(payload, request, user)


@router.post("/admin/users/current/revoke-license", summary="Revoke the current environment license")
async def admin_revoke_current_license(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    _require_admin(user)
    get_license_manager(request).revoke()
    return await publish_license_snapshot(request)


@compat_router.post("/admin/users/current/revoke-license", summary="Revoke the current environment license")
async def admin_revoke_current_license_compat(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    return await admin_revoke_current_license(request, user)


@router.put("/admin/plans/{plan_code}", summary="Update plan services, trial days, and prices")
async def admin_update_plan(
    plan_code: str,
    payload: AdminPlanUpdateRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    _require_admin(user)
    return get_license_manager(request).update_plan(
        plan_code=plan_code,
        trial_days=payload.trial_days,
        allowed_services=payload.allowed_services,
        monthly_price=payload.monthly_price,
        yearly_price=payload.yearly_price,
        annual_discount_percent=payload.annual_discount_percent,
    )


@compat_router.put("/admin/plans/{plan_code}", summary="Update plan services, trial days, and prices")
async def admin_update_plan_compat(
    plan_code: str,
    payload: AdminPlanUpdateRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    return await admin_update_plan(plan_code, payload, request, user)


@router.get("/admin/stripe/settings", summary="Return current Stripe settings")
async def get_admin_stripe_settings(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    _require_admin(user)
    snapshot = get_license_manager(request).admin_snapshot()
    return snapshot.get("stripe_settings") or {}


@compat_router.get("/admin/stripe/settings", summary="Return current Stripe settings")
async def get_admin_stripe_settings_compat(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    return await get_admin_stripe_settings(request, user)


@router.put("/admin/stripe/settings", summary="Update Stripe test/live settings")
async def update_admin_stripe_settings(
    payload: StripeSettingsRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    _require_admin(user)
    return get_license_manager(request).update_stripe_settings(payload.model_dump(exclude_none=True))


@compat_router.put("/admin/stripe/settings", summary="Update Stripe test/live settings")
async def update_admin_stripe_settings_compat(
    payload: StripeSettingsRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    return await update_admin_stripe_settings(payload, request, user)


@router.get("/admin/waiting-list", summary="List waiting-list entries and notification logs")
async def admin_waiting_list(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    _require_admin(user)
    snapshot = get_license_manager(request).admin_snapshot()
    return {
        "waiting_list": snapshot.get("waiting_list") or [],
        "notification_events": snapshot.get("notification_events") or [],
    }


@compat_router.get("/admin/waiting-list", summary="List waiting-list entries and notification logs")
async def admin_waiting_list_compat(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    return await admin_waiting_list(request, user)


@router.post("/admin/waiting-list/{entry_id}/notify", summary="Mark a waiting-list email as sent")
async def admin_notify_waiting_list(
    entry_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    _require_admin(user)
    entry = get_license_manager(request).notify_waiting_list(entry_id)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="waiting_list_entry_not_found")
    return entry


@compat_router.post("/admin/waiting-list/{entry_id}/notify", summary="Mark a waiting-list email as sent")
async def admin_notify_waiting_list_compat(
    entry_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    return await admin_notify_waiting_list(entry_id, request, user)
