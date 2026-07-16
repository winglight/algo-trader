"""Main API endpoints for the controlled broker adapter switch."""

from __future__ import annotations

import os

from fastapi import APIRouter, Header, HTTPException, Request, status
from pydantic import BaseModel

from src.common.broker_switch import BrokerSwitchStoreError
from src.server.broker_switch import BrokerAdapterSwitchOrchestrator, BrokerSwitchConflict


router = APIRouter(prefix="/runtime", tags=["broker-runtime"])


class RecoverRequest(BaseModel):
    action: str = "rollback_previous"


class ActivateRequest(BaseModel):
    allow_current_positions: bool = False
    override_reason: str | None = None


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


@router.get("/broker-adapters")
async def list_broker_adapters(request: Request):
    try:
        return await _orchestrator(request).list_adapters()
    except BrokerSwitchStoreError as exc:
        raise _system_failure(exc) from exc


@router.post("/broker-adapters/{adapter_id}/validate")
async def validate_broker_adapter(adapter_id: str, request: Request):
    try:
        return await _orchestrator(request).validate(adapter_id)
    except Exception as exc:
        raise _system_failure(exc) from exc


@router.post("/broker-adapters/{adapter_id}/activate", status_code=status.HTTP_202_ACCEPTED)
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


@router.get("/broker-adapter-switches/{operation_id}")
async def get_broker_adapter_switch(operation_id: str, request: Request):
    try:
        operation = await _orchestrator(request).get_operation(operation_id)
    except BrokerSwitchStoreError as exc:
        raise _system_failure(exc) from exc
    if operation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Operation not found")
    return operation.to_dict()


@router.post("/broker-adapter-switches/{operation_id}/recover")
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
