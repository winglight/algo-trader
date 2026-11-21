"""Main API facade for Broker Runner's database-backed account profiles."""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status

from .broker_runtime import _orchestrator
from src.server.broker_switch import BrokerSwitchConflict
from ati_shared_sdk.common.http_security import AuthenticatedUser, get_current_user


router = APIRouter(prefix="/runtime", tags=["broker-accounts"])
LOGGER = logging.getLogger(__name__)
PROFILE_OPERATION_TOPIC = "broker.profile.operation"


def _require_admin(user: AuthenticatedUser) -> None:
    if "admin" not in user.roles:
        raise HTTPException(status_code=403, detail="admin role required")


def _runner_url(request: Request) -> str:
    control = _orchestrator(request).control
    value = str(getattr(control, "broker_runner_url", "") or "").rstrip("/")
    if not value:
        raise HTTPException(
            status_code=503,
            detail={"code": "BROKER_PROFILE_API_UNAVAILABLE", "message": "Broker Runner URL is unavailable."},
        )
    return value


async def _proxy(
    request: Request,
    method: str,
    path: str,
    *,
    body: Any = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any, httpx.Headers]:
    internal_headers = dict(headers or {})
    internal_headers["X-Broker-Admin-Token"] = str(
        os.environ.get("BROKER_RUNNER_ADMIN_TOKEN") or ""
    )
    internal_headers["X-Service-Identity"] = "main-api"
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await client.request(
                method,
                f"{_runner_url(request)}{path}",
                json=body,
                headers=internal_headers,
            )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": "BROKER_PROFILE_API_UNAVAILABLE", "message": str(exc)},
        ) from exc
    payload = response.json() if response.content else None
    if response.status_code >= 400:
        detail = payload.get("detail") if isinstance(payload, dict) else payload
        raise HTTPException(status_code=response.status_code, detail=detail)
    return response.status_code, payload, response.headers


async def _publish_profile_operation(
    request: Request,
    *,
    action: str,
    profile_id: str,
    result: Any = None,
) -> None:
    """Publish a secret-free CRUD completion for live UI refresh and audit."""

    operation_id = None
    revision = None
    if isinstance(result, dict):
        operation_id = result.get("operation_id")
        revision = result.get("revision")
    request_id = str(getattr(request.state, "request_id", None) or "") or None
    payload = {
        "operation_id": str(operation_id or request_id or ""),
        "operation_type": action,
        "profile_id": profile_id,
        "status": "completed",
        "revision": revision,
        "correlation_id": request_id,
        "occurred_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        hub = getattr(request.app.state, "websocket_hub", None)
        if hub is not None:
            await hub.broadcast(PROFILE_OPERATION_TOPIC, payload)
        reporter = getattr(request.app.state, "audit_reporter", None)
        if reporter is not None and getattr(reporter, "enabled", False):
            reporter.emit_nowait(
                event_name=PROFILE_OPERATION_TOPIC,
                stage=action,
                level="info",
                correlation_id=request_id,
                params=payload,
            )
    except Exception:  # pragma: no cover - telemetry must not fail the mutation
        LOGGER.debug("Failed to publish Broker Profile operation", exc_info=True)


@router.get("/broker-adapter-types")
async def list_broker_adapter_types(request: Request, installed: bool = True):
    del installed  # The Broker Runner endpoint is installed-only by construction.
    _, payload, _ = await _proxy(request, "GET", "/broker/admin/adapter-types")
    return payload


@router.get('/broker-stream-diagnostics')
async def broker_stream_diagnostics(request: Request, user: AuthenticatedUser = Depends(get_current_user)):
    _require_admin(user)
    _, payload, _ = await _proxy(request, 'GET', '/broker/connection?include_option_stream_identity=true')
    result = payload.get('option_stream_diagnostics') if isinstance(payload, dict) else None
    if not isinstance(result, dict) or result.get('schema') != 'broker.option-stream-diagnostics/v1':
        raise HTTPException(status_code=503, detail={'code': 'STREAM_DIAGNOSTIC_UNAVAILABLE',
            'message': 'The active Runner does not expose stream identity diagnostics.'})
    # Never pass through the adapter's generic connection/configuration fields.
    return result


@router.get("/execution-settings")
async def get_execution_settings(request: Request):
    _, result, _ = await _proxy(request, "GET", "/broker/admin/execution-settings")
    return result


@router.put("/execution-settings")
async def put_execution_settings(payload: dict[str, Any], request: Request, user: AuthenticatedUser = Depends(get_current_user)):
    _require_admin(user)
    _, result, _ = await _proxy(request, "PUT", "/broker/admin/execution-settings", body=payload)
    return result


@router.get("/broker-accounts/{profile_id}/order-settings")
async def get_account_order_settings(profile_id: str, request: Request):
    _, result, _ = await _proxy(request, "GET", f"/broker/admin/profiles/{quote(profile_id, safe='')}/order-settings")
    return result


@router.put("/broker-accounts/{profile_id}/order-settings")
async def put_account_order_settings(profile_id: str, payload: dict[str, Any], request: Request, user: AuthenticatedUser = Depends(get_current_user)):
    _require_admin(user)
    _, result, _ = await _proxy(request, "PUT", f"/broker/admin/profiles/{quote(profile_id, safe='')}/order-settings", body=payload)
    return result


@router.get("/broker-accounts")
async def list_broker_accounts(request: Request):
    _, payload, _ = await _proxy(request, "GET", "/broker/admin/profiles")
    return payload


@router.post("/broker-accounts", status_code=status.HTTP_201_CREATED)
async def create_broker_account(
    payload: dict[str, Any],
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthenticatedUser = Depends(get_current_user),
):
    _require_admin(user)
    _, result, _ = await _proxy(
        request,
        "POST",
        "/broker/admin/profiles",
        body=payload,
        headers={"Idempotency-Key": str(idempotency_key or "")},
    )
    await _publish_profile_operation(
        request,
        action="create",
        profile_id=str(result.get("profile_id") or "") if isinstance(result, dict) else "",
        result=result,
    )
    return result


@router.get("/broker-accounts/{profile_id}")
async def get_broker_account(profile_id: str, request: Request, response: Response):
    _, payload, headers = await _proxy(
        request, "GET", f"/broker/admin/profiles/{quote(profile_id, safe='')}"
    )
    if headers.get("etag"):
        response.headers["ETag"] = headers["etag"]
    return payload


@router.get("/broker-accounts/{profile_id}/accounts")
async def get_profile_accounts(profile_id: str, request: Request):
    _, payload, _ = await _proxy(
        request, "GET", f"/broker/admin/profiles/{quote(profile_id, safe='')}/accounts")
    return payload


@router.post("/broker-accounts/{profile_id}/accounts/register-observed")
async def register_profile_observed_account(
    profile_id: str, payload: dict[str, Any], request: Request,
    if_match: str | None = Header(default=None, alias="If-Match"),
    user: AuthenticatedUser = Depends(get_current_user),
):
    _require_admin(user)
    _, result, _ = await _proxy(
        request, "POST", f"/broker/admin/profiles/{quote(profile_id, safe='')}/accounts/register-observed",
        body=payload, headers={"If-Match": str(if_match or "")})
    await _publish_profile_operation(request, action="register-account", profile_id=profile_id, result=result)
    return result


@router.patch("/broker-accounts/{profile_id}")
async def update_broker_account(
    profile_id: str,
    payload: dict[str, Any],
    request: Request,
    response: Response,
    if_match: str | None = Header(default=None, alias="If-Match"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthenticatedUser = Depends(get_current_user),
):
    _require_admin(user)
    _, result, headers = await _proxy(
        request,
        "PATCH",
        f"/broker/admin/profiles/{quote(profile_id, safe='')}",
        body=payload,
        headers={
            "If-Match": str(if_match or ""),
            "Idempotency-Key": str(idempotency_key or ""),
        },
    )
    if headers.get("etag"):
        response.headers["ETag"] = headers["etag"]
    await _publish_profile_operation(
        request, action="update", profile_id=profile_id, result=result
    )
    return result


@router.get("/broker-accounts/{profile_id}/option-fees")
async def get_broker_option_fees(profile_id: str, request: Request,
                                 user: AuthenticatedUser = Depends(get_current_user)):
    _require_admin(user)
    _, result, _ = await _proxy(request, "GET",
        f"/broker/admin/profiles/{quote(profile_id, safe='')}/option-fees")
    return result


@router.patch("/broker-accounts/{profile_id}/option-fees")
async def configure_broker_option_fees(
    profile_id: str, payload: dict[str, Any], request: Request, response: Response,
    if_match: str | None = Header(default=None, alias="If-Match"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthenticatedUser = Depends(get_current_user),
):
    _require_admin(user)
    _, result, headers = await _proxy(request, "PATCH",
        f"/broker/admin/profiles/{quote(profile_id, safe='')}/option-fees", body=payload,
        headers={"If-Match": str(if_match or ""), "Idempotency-Key": str(idempotency_key or "")})
    if headers.get("etag"):
        response.headers["ETag"] = headers["etag"]
    await _publish_profile_operation(request, action="configure-option-fees", profile_id=profile_id, result=result)
    return result


@router.patch("/broker-accounts/{profile_id}/flex")
async def configure_broker_account_flex(
    profile_id: str,
    payload: dict[str, Any],
    request: Request,
    response: Response,
    if_match: str | None = Header(default=None, alias="If-Match"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthenticatedUser = Depends(get_current_user),
):
    _require_admin(user)
    _, result, headers = await _proxy(
        request, "PATCH", f"/broker/admin/profiles/{quote(profile_id, safe='')}/flex",
        body=payload, headers={"If-Match": str(if_match or ""),
                               "Idempotency-Key": str(idempotency_key or "")},
    )
    if headers.get("etag"):
        response.headers["ETag"] = headers["etag"]
    await _publish_profile_operation(request, action="configure-flex", profile_id=profile_id, result=result)
    return result


@router.delete("/broker-accounts/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_broker_account(
    profile_id: str,
    request: Request,
    if_match: str | None = Header(default=None, alias="If-Match"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthenticatedUser = Depends(get_current_user),
):
    _require_admin(user)
    await _proxy(
        request,
        "DELETE",
        f"/broker/admin/profiles/{quote(profile_id, safe='')}",
        headers={
            "If-Match": str(if_match or ""),
            "Idempotency-Key": str(idempotency_key or ""),
        },
    )
    await _publish_profile_operation(request, action="delete", profile_id=profile_id)
    return Response(status_code=204)


@router.post("/broker-accounts/{profile_id}/activate", status_code=status.HTTP_202_ACCEPTED)
async def activate_broker_account(
    profile_id: str,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthenticatedUser = Depends(get_current_user),
):
    _require_admin(user)
    try:
        operation, started = await _orchestrator(request).activate(
            target=profile_id,
            idempotency_key=str(idempotency_key or ""),
            actor=str(getattr(request.state, "username", None) or "local-user"),
            correlation_id=str(getattr(request.state, "request_id", None) or ""),
        )
    except BrokerSwitchConflict as exc:
        raise HTTPException(
            status_code=409, detail={"code": exc.code, "message": str(exc)}
        ) from exc
    result = operation.to_dict()
    result["started"] = started
    return result


@router.get("/broker-accounts/{profile_id}/fund-state")
async def get_broker_account_fund_state(profile_id: str, request: Request):
    _, payload, _ = await _proxy(
        request, "GET", f"/broker/admin/profiles/{quote(profile_id, safe='')}/fund-state"
    )
    return payload


@router.post("/broker-accounts/{profile_id}/fund-state/refresh")
async def refresh_broker_account_funds(profile_id: str, request: Request,
    user: AuthenticatedUser = Depends(get_current_user)):
    _require_admin(user)
    _, payload, _ = await _proxy(request, 'POST',
        f"/broker/admin/profiles/{quote(profile_id, safe='')}/fund-state/refresh")
    await _publish_profile_operation(request, action='fund-refresh', profile_id=profile_id)
    return payload


@router.get("/broker-accounts/{profile_id}/equity")
async def get_broker_account_equity(profile_id: str, request: Request):
    query = f"?{request.url.query}" if request.url.query else ""
    _, payload, _ = await _proxy(
        request,
        "GET",
        f"/broker/admin/profiles/{quote(profile_id, safe='')}/equity{query}",
    )
    return payload


@router.get("/broker-profile-operations/{operation_id}")
async def get_broker_profile_operation(operation_id: str, request: Request):
    _, payload, _ = await _proxy(
        request, "GET", f"/broker/admin/operations/{quote(operation_id, safe='')}"
    )
    return payload



class IBAccountModeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["paper", "live"]
    expected_mode: Literal["paper", "live"]
    expected_identity_hash: str = Field(min_length=1)
    confirm_live: bool = False


def _ib_mode(request):
    from src.server.ib_account_mode import IBAccountModeCoordinator
    coordinator = getattr(request.app.state, "ib_account_mode_coordinator", None)
    if coordinator is None:
        coordinator = IBAccountModeCoordinator(_orchestrator(request))
        request.app.state.ib_account_mode_coordinator = coordinator
    return coordinator


@router.get("/broker-accounts/{profile_id}/ib-account-mode")
async def get_ib_account_mode(profile_id: str, request: Request, user: AuthenticatedUser = Depends(get_current_user)):
    _require_admin(user)
    try:
        return await _ib_mode(request).snapshot(profile_id, allow_unavailable=True)
    except BrokerSwitchConflict as exc:
        raise HTTPException(409, detail={"code": exc.code, "message": str(exc)}) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(503, detail={"code": "ib_account_mode_status_unavailable",
            "message": "IB connection status is temporarily unavailable"}) from exc


@router.post("/broker-accounts/{profile_id}/ib-account-mode", status_code=202)
async def change_ib_account_mode(profile_id: str, payload: IBAccountModeRequest, request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthenticatedUser = Depends(get_current_user)):
    _require_admin(user)
    try:
        return await _ib_mode(request).start(profile_id, payload, str(idempotency_key or ""),
            user.username, str(getattr(request.state, "request_id", "") or ""))
    except BrokerSwitchConflict as exc:
        raise HTTPException(409, detail={"code": exc.code, "message": str(exc)}) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(503, detail={"code": "ib_account_mode_status_unavailable",
            "message": "IB connection status is temporarily unavailable"}) from exc


@router.post("/broker-accounts/{profile_id}/ib-account-mode/recover", status_code=202)
async def recover_ib_account_mode(profile_id: str, request: Request, user: AuthenticatedUser = Depends(get_current_user)):
    _require_admin(user)
    if profile_id != "ibkr_paper":
        raise HTTPException(422, detail="Select the installed IB connection")
    try:
        return await _ib_mode(request).recover()
    except BrokerSwitchConflict as exc:
        raise HTTPException(409, detail={"code": exc.code, "message": str(exc)}) from exc
