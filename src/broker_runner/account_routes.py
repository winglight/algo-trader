"""Internal Broker Runner admin API for database-backed account profiles."""

from __future__ import annotations

import hmac
from datetime import date, datetime
from typing import Any, Mapping

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from .account_service import BrokerAccountManagementError, BrokerAccountProfileService


async def _authenticate_internal_service(
    request: Request,
    x_broker_admin_token: str | None = Header(default=None, alias="X-Broker-Admin-Token"),
    x_service_identity: str | None = Header(default=None, alias="X-Service-Identity"),
) -> None:
    expected = str(getattr(request.app.state, "broker_admin_api_token", "") or "")
    supplied = str(x_broker_admin_token or "")
    if not expected or not hmac.compare_digest(expected, supplied):
        raise HTTPException(
            status_code=401,
            detail={
                "code": "BROKER_ADMIN_AUTHENTICATION_REQUIRED",
                "message": "Broker Runner service authentication failed.",
            },
        )
    request.state.service_identity = str(x_service_identity or "internal-service")[:191]


router = APIRouter(
    prefix="/broker/admin",
    tags=["broker-account-admin"],
    dependencies=[Depends(_authenticate_internal_service)],
)


class ProfileCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile_id: str
    adapter_type: str
    display_name: str
    environment: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    secrets: dict[str, Any] = Field(default_factory=dict)


class ProfileUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str | None = None
    enabled: bool | None = None
    config: dict[str, Any] | None = None
    secret_action: str = "keep"
    secrets: dict[str, Any] | None = None


def _service(request: Request) -> BrokerAccountProfileService:
    value = getattr(request.app.state, "broker_account_profile_service", None)
    if value is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "BROKER_PROFILE_DATABASE_UNAVAILABLE",
                "message": "Database-backed broker profiles are not enabled.",
            },
        )
    return value


def _actor(request: Request) -> str:
    return str(getattr(request.state, "service_identity", None) or "main-api")


def _revision(if_match: str | None) -> int:
    if not if_match:
        raise HTTPException(
            status_code=428,
            detail={"code": "IF_MATCH_REQUIRED", "message": "If-Match revision is required."},
        )
    value = if_match.strip().strip('W/').strip('"')
    try:
        return int(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "IF_MATCH_INVALID", "message": "If-Match must contain a revision."},
        ) from exc


def _idempotency_key(value: str | None) -> str:
    key = str(value or "").strip()
    if not key:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "IDEMPOTENCY_KEY_REQUIRED",
                "message": "Idempotency-Key is required.",
            },
        )
    return key


async def _domain(call):
    try:
        return await call
    except BrokerAccountManagementError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


@router.get("/adapter-types")
async def list_adapter_types(request: Request) -> list[dict[str, Any]]:
    return await _domain(_service(request).list_adapter_types())


@router.get("/profiles")
async def list_profiles(request: Request) -> dict[str, Any]:
    active = str(getattr(request.app.state, "active_profile_id", "") or "")
    return {
        "active_profile_id": active or None,
        "profiles": await _domain(
            _service(request).list_profiles(active_profile_id=active or None)
        ),
    }


@router.post("/profiles", status_code=status.HTTP_201_CREATED)
async def create_profile(
    payload: ProfileCreateRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    return await _domain(
        _service(request).create_profile(
            payload.model_dump(exclude_none=True),
            actor=_actor(request),
            idempotency_key=_idempotency_key(idempotency_key),
            correlation_id=str(getattr(request.state, "request_id", None) or ""),
        )
    )


@router.get("/profiles/{profile_id}")
async def get_profile(profile_id: str, request: Request, response: Response) -> dict[str, Any]:
    active = str(getattr(request.app.state, "active_profile_id", "") or "")
    result = await _domain(
        _service(request).get_profile(profile_id, active_profile_id=active or None)
    )
    response.headers["ETag"] = f'"{result["revision"]}"'
    return result


@router.patch("/profiles/{profile_id}")
async def update_profile(
    profile_id: str,
    payload: ProfileUpdateRequest,
    request: Request,
    response: Response,
    if_match: str | None = Header(default=None, alias="If-Match"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    body = payload.model_dump(exclude_none=True)
    if profile_id == str(getattr(request.app.state, "active_profile_id", "")) and (
        "config" in body
        or body.get("secret_action", "keep") != "keep"
        or body.get("enabled") is False
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "BROKER_PROFILE_ACTIVE_UPDATE_REQUIRES_GATE",
                "message": "Active connection settings require the controlled switch gate.",
            },
        )
    result = await _domain(
        _service(request).update_profile(
            profile_id,
            body,
            expected_revision=_revision(if_match),
            actor=_actor(request),
            idempotency_key=_idempotency_key(idempotency_key),
            correlation_id=str(getattr(request.state, "request_id", None) or ""),
        )
    )
    response.headers["ETag"] = f'"{result["revision"]}"'
    return result


@router.delete("/profiles/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_profile(
    profile_id: str,
    request: Request,
    if_match: str | None = Header(default=None, alias="If-Match"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Response:
    await _domain(
        _service(request).delete_profile(
            profile_id,
            expected_revision=_revision(if_match),
            actor=_actor(request),
            active_profile_id=str(getattr(request.app.state, "active_profile_id", "") or "") or None,
            idempotency_key=_idempotency_key(idempotency_key),
            correlation_id=str(getattr(request.state, "request_id", None) or ""),
        )
    )
    return Response(status_code=204)


@router.post("/profiles/{profile_id}/validate")
async def validate_profile(
    profile_id: str,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    return await _domain(
        _service(request).validate_profile(
            profile_id,
            actor=_actor(request),
            idempotency_key=_idempotency_key(idempotency_key),
            correlation_id=str(getattr(request.state, "request_id", None) or ""),
        )
    )


@router.get("/profiles/{profile_id}/fund-state")
async def get_fund_state(profile_id: str, request: Request) -> Mapping[str, Any]:
    result = await _domain(_service(request).get_profile(profile_id))
    return {
        "profile_id": profile_id,
        "broker_account": result.get("broker_account"),
        "fund_state": result.get("fund_state"),
    }


@router.get("/profiles/{profile_id}/equity")
async def get_equity(
    profile_id: str,
    request: Request,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> Mapping[str, Any]:
    return await _domain(
        _service(request).equity(profile_id, start_at=start_at, end_at=end_at)
    )


@router.get("/accounts/{broker_account_id}/equity")
async def get_account_daily_equity(
    broker_account_id: str,
    request: Request,
    start_date: date | None = None,
    end_date: date | None = None,
) -> Mapping[str, Any]:
    return await _domain(
        _service(request).daily_equity_for_account(
            broker_account_id, start_date=start_date, end_date=end_date
        )
    )


@router.post("/bootstrap/import")
async def deployment_bootstrap_import(payload: dict[str, Any], request: Request) -> dict[str, Any]:
    if payload.get("operation") != "rebind_active_deployment_account":
        raise HTTPException(
            status_code=422,
            detail={"code": "BOOTSTRAP_OPERATION_INVALID", "message": "Unsupported bootstrap operation."},
        )
    profile_id = str(payload.get("profile_id") or "")
    adapter = getattr(request.app.state, "adapter", None)
    if adapter is None or profile_id != str(getattr(request.app.state, "active_profile_id", "")):
        raise HTTPException(
            status_code=409,
            detail={"code": "DEPLOYMENT_PROFILE_NOT_ACTIVE", "message": "Deployment profile must be active."},
        )
    rows = list(await adapter.get_account_summary(None))
    return await _domain(
        _service(request).replace_deployment_account(profile_id, rows, actor=_actor(request))
    )


@router.get("/operations/{operation_id}")
async def get_operation(operation_id: str, request: Request) -> Mapping[str, Any]:
    row = await _service(request).repository.get_operation(operation_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Operation not found")
    return _service(request)._json_safe(row)
