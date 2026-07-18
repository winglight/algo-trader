"""Main API endpoints for the controlled broker adapter switch."""

from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field

from ati_shared_sdk.common.broker_switch import BrokerSwitchStatus, BrokerSwitchStoreError
from src.server.broker_switch import BrokerAdapterSwitchOrchestrator, BrokerSwitchConflict


router = APIRouter(prefix="/runtime", tags=["broker-runtime"])


class RecoverRequest(BaseModel):
    action: str = "rollback_previous"


class ActivateRequest(BaseModel):
    allow_current_positions: bool = False
    override_reason: str | None = None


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
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "code": getattr(exc, "code", "broker_switch_preflight_unavailable"),
            "message": str(exc),
        },
    )


@router.get(
    "/broker-adapters",
    response_model=BrokerRuntimeResponse,
    summary="List broker adapter runtime state",
)
async def list_broker_adapters(request: Request):
    try:
        return await _orchestrator(request).list_adapters()
    except BrokerSwitchStoreError as exc:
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
    payload = payload or ActivateRequest()
    overrides: list[str] = []
    if payload.allow_current_positions:
        override_enabled = str(
            os.environ.get(
                "BROKER_ADAPTER_SWITCH_POSITION_OVERRIDE_ENABLED", "false"
            )
        ).strip().lower() in {"1", "true", "yes", "on"}
        if not override_enabled or not str(payload.override_reason or "").strip():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "broker_switch_position_override_not_authorized",
                    "message": "Current-position override requires an enabled maintenance flag and an audit reason",
                },
            )
        overrides.append("current_positions")
    try:
        operation, started = await _orchestrator(request).activate(
            target=adapter_id,
            idempotency_key=idempotency_key or "",
            actor=str(getattr(request.state, "username", None) or "local-user"),
            correlation_id=str(getattr(request.state, "request_id", None) or ""),
            authorized_overrides=overrides,
            override_reason=payload.override_reason,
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
