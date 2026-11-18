"""Main API endpoints for the controlled broker adapter switch."""

from __future__ import annotations

import logging
import os
from typing import Any, Literal

from fastapi import APIRouter, Header, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field

from ati_shared_sdk.common.broker_switch import BrokerSwitchStatus, BrokerSwitchStoreError
from src.server.broker_switch import BrokerAdapterSwitchOrchestrator, BrokerSwitchConflict


router = APIRouter(prefix="/runtime", tags=["broker-runtime"])
LOGGER = logging.getLogger(__name__)


class RecoverRequest(BaseModel):
    action: str = "rollback_previous"


class ActivateRequest(BaseModel):
    pass


class ProviderArmRequest(BaseModel):
    account: str
    contract_id: str
    template_hash: str
    quantity: int
    local_device_id: str
    confirm: bool


class ProviderKillSwitchRequest(BaseModel):
    reason: str


class ProviderFlattenRequest(BaseModel):
    confirm: bool


class ProviderModeDeactivateRequest(BaseModel):
    confirm: bool


class ExecutionModeChangeRequest(BaseModel):
    execution_mode: Literal["dry_run", "read_only"]
    confirm: bool


class ExecutionModeChangeResponse(BaseModel):
    profile_id: str
    previous_execution_mode: str
    execution_mode: str
    changed: bool
    status: str
    operation_id: str | None = None


class BrokerProfileResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    profile_id: str
    display_name: str | None = None
    environment: str | None = None
    enabled: bool
    installed: bool
    configured: bool
    configuration_status: str | None = None
    active: bool = False
    adapter_version: str | None = None
    protocol_version: str | None = None
    capabilities: dict[str, Any] | None = None
    execution_mode: str | None = None
    dry_run: bool | None = None
    diagnostic_codes: list[str] = Field(default_factory=list)


class BrokerSwitchBlockerResponse(BaseModel):
    code: str
    source: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class BrokerSwitchOperationResponse(BaseModel):
    operation_id: str
    previous_adapter_id: str
    target_adapter_id: str
    status: BrokerSwitchStatus
    actor: str
    correlation_id: str
    idempotency_key: str
    created_at: str
    updated_at: str
    transition_sequence: int
    blockers: list[BrokerSwitchBlockerResponse] = Field(default_factory=list)
    error_code: str | None = None
    error_message: str | None = None
    recovery: dict[str, Any] = Field(default_factory=dict)
    authorized_overrides: list[str] = Field(default_factory=list)
    override_reason: str | None = None
    started: bool | None = None


class BrokerRuntimeResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    registry_mode: bool = False
    active_profile_id: str | None = None
    profiles: list[BrokerProfileResponse]
    switch: BrokerSwitchOperationResponse | None = None
    gate_active: bool
    control_plane_available: bool = True
    error: dict[str, Any] | None = None


class BrokerSelectorAccount(BaseModel):
    display_name: str | None = None
    broker_account_masked: str | None = None


class BrokerSelectorCapabilities(BaseModel):
    asset_classes: list[str] = Field(default_factory=list)
    account_features: list[str] = Field(default_factory=list)


class BrokerSelectorProfile(BaseModel):
    profile_id: str
    display_name: str | None = None
    environment: str | None = None
    adapter_type: str | None = None
    current_broker_account_id: str | None = None
    broker_account: BrokerSelectorAccount | None = None
    enabled: bool
    installed: bool
    configured: bool
    active: bool = False
    execution_mode: str | None = None
    capabilities: BrokerSelectorCapabilities | None = None


class BrokerSelectorResponse(BrokerRuntimeResponse):
    model_config = ConfigDict(extra="ignore")
    profiles: list[BrokerSelectorProfile]


class BrokerTargetValidationResponse(BaseModel):
    adapter_id: str
    valid: bool
    blockers: list[BrokerSwitchBlockerResponse] = Field(default_factory=list)


def _enabled() -> bool:
    return str(os.environ.get("BROKER_ADAPTER_SWITCH_ENABLED", "false")).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _orchestrator(request: Request) -> BrokerAdapterSwitchOrchestrator:
    if not _enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    value = getattr(request.app.state, "broker_switch_orchestrator", None)
    if value is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "broker_switch_preflight_unavailable", "message": "Broker switch control plane is unavailable"},
        )
    return value


def _system_failure(exc: Exception) -> HTTPException:
    message = str(exc).strip() or "Broker switch preflight is unavailable"
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "code": getattr(exc, "code", "broker_switch_preflight_unavailable"),
            "message": message,
        },
    )


@router.get(
    "/broker-adapters",
    response_model=BrokerRuntimeResponse,
    summary="List broker adapter runtime state",
)
async def list_broker_adapters(request: Request):
    return await _broker_adapter_snapshot(request)


@router.get(
    "/broker-adapters/selector",
    response_model=BrokerSelectorResponse,
    summary="Get compact broker and account choices",
)
async def list_broker_selector(request: Request):
    return await _broker_adapter_snapshot(request, selector=True)


async def _broker_adapter_snapshot(request: Request, *, selector: bool = False):
    try:
        orchestrator = _orchestrator(request)
        return await orchestrator.list_adapters(selector=True) if selector else await orchestrator.list_adapters()
    except HTTPException:
        raise
    except BrokerSwitchStoreError as exc:
        LOGGER.warning("Broker adapter snapshot is temporarily unavailable: %s", exc)
        return {
            "registry_mode": True,
            "active_profile_id": None,
            "profiles": [],
            "switch": None,
            "gate_active": True,
            "control_plane_available": False,
            "error": {
                "code": getattr(exc, "code", "broker_switch_preflight_unavailable"),
                "message": str(exc).strip() or "Broker switch preflight is unavailable",
            },
        }
    except Exception as exc:
        LOGGER.exception("Broker adapter snapshot is temporarily unavailable")
        return {
            "registry_mode": True,
            "active_profile_id": None,
            "profiles": [],
            "switch": None,
            "gate_active": True,
            "control_plane_available": False,
            "error": {
                "code": getattr(exc, "code", "broker_switch_preflight_unavailable"),
                "message": str(exc).strip() or "Broker switch preflight is unavailable",
            },
        }


@router.get("/broker-provider/status", summary="Get provider_api activation state")
async def get_broker_provider_status(request: Request):
    try:
        return await _orchestrator(request).provider_status()
    except BrokerSwitchConflict as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except Exception as exc:
        raise _system_failure(exc) from exc


@router.post("/broker-provider/arm", summary="Manually arm provider_api execution")
async def arm_broker_provider(payload: ProviderArmRequest, request: Request):
    confirmation = {
        "account": payload.account,
        "contractId": payload.contract_id,
        "templateHash": payload.template_hash,
        "quantity": payload.quantity,
        "localDeviceId": payload.local_device_id,
        "confirm": payload.confirm,
    }
    try:
        return await _orchestrator(request).arm_provider(confirmation)
    except BrokerSwitchConflict as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except Exception as exc:
        raise _system_failure(exc) from exc


@router.post("/broker-provider/kill-switch", summary="Engage provider_api kill switch")
async def engage_broker_provider_kill_switch(
    payload: ProviderKillSwitchRequest, request: Request
):
    try:
        return await _orchestrator(request).engage_provider_kill_switch(payload.reason)
    except BrokerSwitchConflict as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except Exception as exc:
        raise _system_failure(exc) from exc


@router.post("/broker-provider/flatten", summary="Explicitly flatten provider position")
async def flatten_broker_provider(payload: ProviderFlattenRequest, request: Request):
    if payload.confirm is not True:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "broker_provider_flatten_confirmation_required", "message": "confirm=true is required"},
        )
    try:
        return await _orchestrator(request).flatten_provider()
    except BrokerSwitchConflict as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except Exception as exc:
        raise _system_failure(exc) from exc


@router.post(
    "/broker-adapters/{adapter_id}/validate",
    response_model=BrokerTargetValidationResponse,
    summary="Validate a broker adapter switch target",
)
async def validate_broker_adapter(adapter_id: str, request: Request):
    try:
        return await _orchestrator(request).validate(adapter_id)
    except Exception as exc:
        raise _system_failure(exc) from exc


@router.post(
    "/broker-adapters/{adapter_id}/execution-mode",
    response_model=ExecutionModeChangeResponse,
    summary="Safely change a Prop Firm adapter between dry_run and read_only",
)
async def change_broker_execution_mode(
    adapter_id: str, payload: ExecutionModeChangeRequest, request: Request
):
    if payload.confirm is not True:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "broker_execution_mode_confirmation_required",
                "message": "confirm=true is required to change execution mode",
            },
        )
    try:
        return await _orchestrator(request).change_execution_mode(
            profile_id=adapter_id,
            target_mode=payload.execution_mode,
            actor=str(getattr(request.state, "username", None) or "local-user"),
            correlation_id=str(getattr(request.state, "request_id", None) or ""),
        )
    except BrokerSwitchConflict as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except BrokerSwitchStoreError as exc:
        raise _system_failure(exc) from exc
    except Exception as exc:
        raise _system_failure(exc) from exc


@router.post(
    "/broker-adapters/{adapter_id}/provider-api/activate",
    response_model=ExecutionModeChangeResponse,
    summary="Run the controlled transition into disarmed provider_api mode",
)
async def activate_broker_provider_mode(
    adapter_id: str, payload: ProviderArmRequest, request: Request
):
    confirmation = {
        "account": payload.account,
        "contractId": payload.contract_id,
        "templateHash": payload.template_hash,
        "quantity": payload.quantity,
        "localDeviceId": payload.local_device_id,
        "confirm": payload.confirm,
    }
    if payload.confirm is not True:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "broker_provider_activation_confirmation_required",
                "message": "confirm=true is required to activate provider_api mode",
            },
        )
    try:
        return await _orchestrator(request).change_execution_mode(
            profile_id=adapter_id,
            target_mode="provider_api",
            actor=str(getattr(request.state, "username", None) or "local-user"),
            correlation_id=str(getattr(request.state, "request_id", None) or ""),
            allow_provider_api=True,
            provider_activation_confirmation=confirmation,
        )
    except BrokerSwitchConflict as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except BrokerSwitchStoreError as exc:
        raise _system_failure(exc) from exc
    except Exception as exc:
        raise _system_failure(exc) from exc


@router.post(
    "/broker-adapters/{adapter_id}/provider-api/deactivate",
    response_model=ExecutionModeChangeResponse,
    summary="Exit provider_api mode after disarming and engaging its kill switch",
)
async def deactivate_broker_provider_mode(
    adapter_id: str, payload: ProviderModeDeactivateRequest, request: Request
):
    if payload.confirm is not True:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "broker_provider_deactivation_confirmation_required",
                "message": "confirm=true is required to exit provider_api mode",
            },
        )
    try:
        return await _orchestrator(request).change_execution_mode(
            profile_id=adapter_id,
            target_mode="read_only",
            actor=str(getattr(request.state, "username", None) or "local-user"),
            correlation_id=str(getattr(request.state, "request_id", None) or ""),
            allow_provider_api=True,
        )
    except BrokerSwitchConflict as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except BrokerSwitchStoreError as exc:
        raise _system_failure(exc) from exc
    except Exception as exc:
        raise _system_failure(exc) from exc


@router.post(
    "/broker-execution-mode-changes/{operation_id}/recover",
    response_model=ExecutionModeChangeResponse,
    summary="Recover a failed execution-mode change by restoring its previous mode",
)
async def recover_broker_execution_mode(
    operation_id: str, payload: RecoverRequest, request: Request
):
    if payload.action != "rollback_previous":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "broker_execution_mode_recovery_action_invalid",
                "message": "Only rollback_previous is supported",
            },
        )
    try:
        return await _orchestrator(request).recover_execution_mode(operation_id)
    except BrokerSwitchConflict as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except BrokerSwitchStoreError as exc:
        raise _system_failure(exc) from exc
    except Exception as exc:
        raise _system_failure(exc) from exc


@router.post(
    "/broker-adapters/{adapter_id}/activate",
    response_model=BrokerSwitchOperationResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Start a controlled broker adapter switch",
)
async def activate_broker_adapter(
    adapter_id: str,
    request: Request,
    payload: ActivateRequest | None = None,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    try:
        operation, started = await _orchestrator(request).activate(
            target=adapter_id,
            idempotency_key=idempotency_key or "",
            actor=str(getattr(request.state, "username", None) or "local-user"),
            correlation_id=str(getattr(request.state, "request_id", None) or ""),
            authorized_overrides=(),
            override_reason=None,
        )
        payload = operation.to_dict()
        payload["started"] = started
        return payload
    except BrokerSwitchConflict as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except BrokerSwitchStoreError as exc:
        raise _system_failure(exc) from exc


@router.get(
    "/broker-adapter-switches/{operation_id}",
    response_model=BrokerSwitchOperationResponse,
    summary="Get a broker adapter switch operation",
)
async def get_broker_adapter_switch(operation_id: str, request: Request):
    try:
        operation = await _orchestrator(request).get_operation(operation_id)
    except BrokerSwitchStoreError as exc:
        raise _system_failure(exc) from exc
    if operation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Operation not found")
    return operation.to_dict()


@router.post(
    "/broker-adapter-switches/{operation_id}/recover",
    response_model=BrokerSwitchOperationResponse,
    summary="Recover a broker adapter switch by rolling back",
)
async def recover_broker_adapter_switch(
    operation_id: str, payload: RecoverRequest, request: Request
):
    if payload.action != "rollback_previous":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "broker_switch_recovery_action_invalid", "message": "Only rollback_previous is supported"},
        )
    try:
        return (await _orchestrator(request).recover(operation_id)).to_dict()
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Operation not found") from exc
    except BrokerSwitchConflict as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except BrokerSwitchStoreError as exc:
        raise _system_failure(exc) from exc
