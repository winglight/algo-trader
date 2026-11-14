"""Internal Broker Runner admin API for database-backed account profiles."""

from __future__ import annotations

import hmac
from datetime import date, datetime
from typing import Any, Mapping, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from .account_service import BrokerAccountManagementError, BrokerAccountProfileService
from .execution_settings import ExecutionSettingsConflict, ExecutionSettingsStore
from ati_shared_sdk.common.execution_settings import AccountOrderSettings, GlobalExecutionSettings, validate_account_execution_limits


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


class ObservedAccountRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_identity_hash: str
    environment: str
    confirm_environment: bool


async def _observed_accounts(request: Request, profile_id: str) -> list[str]:
    if profile_id != str(getattr(request.app.state, "active_profile_id", "")):
        return []
    adapter = getattr(request.app.state, "adapter", None)
    if adapter is None:
        return []
    rows = await adapter.get_account_summary(None)
    return [str(item.account or "").strip() for item in rows]


@router.get("/profiles/{profile_id}/accounts")
async def get_profile_accounts(profile_id: str, request: Request):
    # Offline observation must not hide stored accounts or disable their reset UI.
    group = await _domain(_service(request).account_group(profile_id, actual_accounts=[]))
    try:
        actual_accounts = await _observed_accounts(request, profile_id)
    except Exception:
        group["observed"]["status"] = "UNAVAILABLE"
        return group
    return await _domain(_service(request).account_group(profile_id, actual_accounts=actual_accounts))


@router.post("/profiles/{profile_id}/accounts/register-observed")
async def register_profile_observed_account(
    profile_id: str, payload: ObservedAccountRegistration, request: Request,
    if_match: str | None = Header(default=None, alias="If-Match"),
):
    if not payload.confirm_environment:
        raise HTTPException(status_code=422, detail="Confirm the registered account environment explicitly")
    result = await _domain(_service(request).register_observed_account(
        profile_id, actual_accounts=await _observed_accounts(request, profile_id),
        expected_identity_hash=payload.expected_identity_hash, environment=payload.environment,
        expected_revision=_revision(if_match), actor=_actor(request)))
    refresh_binding = getattr(request.app.state, "refresh_active_account_binding", None)
    if refresh_binding is not None:
        await refresh_binding()
    return result


class FlexConfigurationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    config: dict[str, Any]
    secret_action: str = "keep"
    secrets: dict[str, Any] | None = None


class GlobalExecutionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0)
    settings: GlobalExecutionSettings


class AccountOrdersUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0)
    settings: AccountOrderSettings


async def _account_settings_id(request: Request, profile_id: str) -> str | None:
    profile = await _domain(_service(request).get_profile(profile_id))
    account_id = str((profile.get("broker_account") or {}).get("id") or "").strip()
    return account_id or None


@router.get("/execution-settings")
async def get_execution_settings(request: Request):
    store = ExecutionSettingsStore(_service(request).repository)
    return {**await store.read(), "defaults": GlobalExecutionSettings().model_dump(by_alias=True),
            "defaultsVersion": "execution.v1"}


@router.put("/execution-settings")
async def put_execution_settings(payload: GlobalExecutionUpdate, request: Request):
    try:
        return await ExecutionSettingsStore(_service(request).repository).write(
            payload.settings, expected_revision=payload.revision
        )
    except ExecutionSettingsConflict as exc:
        raise HTTPException(status_code=412, detail=str(exc)) from exc


@router.get("/profiles/{profile_id}/order-settings")
async def get_account_order_settings(profile_id: str, request: Request):
    account_id = await _account_settings_id(request, profile_id)
    store = ExecutionSettingsStore(_service(request).repository)
    return {**await store.read(account_id, profile_id=profile_id), "accountId": account_id, "profileId": profile_id,
            "global": await store.read(), "defaults": AccountOrderSettings().model_dump(by_alias=True, exclude_none=True),
            "defaultsVersion": "execution.v1"}


@router.put("/profiles/{profile_id}/order-settings")
async def put_account_order_settings(profile_id: str, payload: AccountOrdersUpdate, request: Request):
    account_id = await _account_settings_id(request, profile_id)
    store = ExecutionSettingsStore(_service(request).repository)
    global_snapshot = await store.read()
    try:
        validate_account_execution_limits(GlobalExecutionSettings.model_validate(global_snapshot["settings"]), payload.settings)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        return await store.write(
            payload.settings, expected_revision=payload.revision, account_id=account_id, profile_id=profile_id
        )
    except ExecutionSettingsConflict as exc:
        raise HTTPException(status_code=412, detail=str(exc)) from exc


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


class OptionFeeConfigurationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config: dict[str, Any] | None = None
    options_fee_source: Literal["BROKER"] | None = None


@router.get("/profiles/{profile_id}/option-fees")
async def get_option_fee_settings(profile_id: str, request: Request):
    from .option_fee_profiles import IBOptionFeeProfiles
    return await _domain(IBOptionFeeProfiles(_service(request)).settings(profile_id))


@router.patch("/profiles/{profile_id}/option-fees")
async def configure_option_fee_settings(
    profile_id: str, payload: OptionFeeConfigurationRequest, request: Request, response: Response,
    if_match: str | None = Header(default=None, alias="If-Match"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    from .option_fee_profiles import IBOptionFeeProfiles
    from pydantic import ValidationError
    try:
        result = await _domain(IBOptionFeeProfiles(_service(request)).configure(
            profile_id, payload.config, options_fee_source=payload.options_fee_source,
            expected_revision=_revision(if_match), actor=_actor(request),
            idempotency_key=_idempotency_key(idempotency_key),
            correlation_id=str(getattr(request.state, "request_id", None) or "")))
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail={"code": "IB_OPTION_FEE_CONFIG_INVALID",
            "message": "Fee assumptions must match the installed official schema."}) from exc
    response.headers["ETag"] = f'"{result["revision"]}"'
    return result


@router.patch("/profiles/{profile_id}/flex")
async def configure_flex(
    profile_id: str, payload: FlexConfigurationRequest, request: Request, response: Response,
    if_match: str | None = Header(default=None, alias="If-Match"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    active = profile_id == str(getattr(request.app.state, "active_profile_id", ""))
    adapter = getattr(request.app.state, "adapter", None) if active else None
    if active and not callable(getattr(adapter, "configure_option_flex", None)):
        raise HTTPException(status_code=503, detail={"code": "IB_FLEX_CONFIGURATION_UNAVAILABLE"})
    result = await _domain(_service(request).configure_flex(
        profile_id, payload.model_dump(exclude_none=True), expected_revision=_revision(if_match),
        actor=_actor(request), idempotency_key=_idempotency_key(idempotency_key),
        correlation_id=str(getattr(request.state, "request_id", None) or ""),
        active_adapter=adapter,
    ))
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


@router.get("/profiles/{profile_id}/fund-state")
async def get_fund_state(profile_id: str, request: Request) -> Mapping[str, Any]:
    result = await _domain(_service(request).get_profile(profile_id))
    return {
        "profile_id": profile_id,
        "broker_account": result.get("broker_account"),
        "fund_state": result.get("fund_state"),
    }


@router.post("/profiles/{profile_id}/fund-state/refresh")
async def refresh_fund_state(profile_id: str, request: Request):
    return await _domain(_service(request).refresh_funds(profile_id))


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


@router.get("/accounts/{broker_account_id}/identity")
async def get_account_identity(broker_account_id: str, request: Request) -> dict[str, str]:
    return await _domain(_service(request).account_identity(broker_account_id))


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
    expected_account = payload.get("expected_account")
    if "expected_account" in payload and (
        not isinstance(expected_account, str) or not expected_account.strip()
    ):
        raise HTTPException(
            status_code=422,
            detail={"code": "DEPLOYMENT_ACCOUNT_EXPECTED_ID_REQUIRED",
                    "message": "The expected deployment account identity must be non-empty."},
        )
    rows = list(await adapter.get_account_summary(None))
    if expected_account is not None:
        accounts = {str(item.account or "").strip() for item in rows}
        if accounts != {expected_account.strip()}:
            raise HTTPException(
                status_code=409,
                detail={"code": "DEPLOYMENT_ACCOUNT_IDENTITY_MISMATCH",
                        "message": "Broker data does not match the expected deployment account."},
            )
    result = await _domain(
        _service(request).replace_deployment_account(profile_id, rows, actor=_actor(request))
    )
    # The broker process stays alive during a deployment-account rebind. Its
    # next HTTP response/callback must use the new logical identity.
    await request.app.state.refresh_active_account_binding()
    return result


@router.get("/operations/{operation_id}")
async def get_operation(operation_id: str, request: Request) -> Mapping[str, Any]:
    row = await _service(request).repository.get_operation(operation_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Operation not found")
    return _service(request)._json_safe(row)


