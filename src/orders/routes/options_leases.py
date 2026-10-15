"""Risk alone claims/renews the private Orders exit-writer fence."""

from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import ValidationError

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.orders_control import WriterLeaseClaim, WriterLeaseRenew
from ati_shared_sdk.common.options.emergency import OptionEmergencyRequest
from ati_shared_sdk.common.options.recovery import OptionRecoveryQuery


async def authenticate(request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    if auth is None:
        raise OptionDomainError("SERVICE_AUTH_UNCONFIGURED", "Options service authentication is not configured.", status=503)
    if request.url.path.endswith("/emergency-close"):
        allowed = frozenset({"options"})
    elif request.url.path.endswith("/emergency-status") or request.method == "GET":
        allowed = frozenset({"risk", "options"})
    else:
        allowed = frozenset({"risk"})
    return auth.authenticate(request.headers.get("authorization"), allowed=allowed)


router = APIRouter(prefix="/internal/options/v1/order-groups/protection-leases", tags=["option-writer-leases"],
                   dependencies=[Depends(authenticate)])


def service(request):
    result = getattr(request.app.state, "option_writer_service", None)
    if result is None:
        raise OptionDomainError("WRITER_STORAGE_UNAVAILABLE", "Orders writer storage is unavailable.", status=503)
    return result


async def parse(request, model):
    try:
        return model.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("WRITER_REQUEST_INVALID", "Writer request does not match the strict contract.") from exc


def request_schema(model):
    schema = model.model_json_schema()
    schema["properties"]["context"] = schema.pop("$defs")["ExecutionTarget"]
    return {"requestBody": {"required": True, "content": {"application/json": {"schema": schema}}}}


@router.post("/{session_id}/claim", openapi_extra=request_schema(WriterLeaseClaim))
async def claim(session_id: str, request: Request):
    return await service(request).claim(session_id, await parse(request, WriterLeaseClaim))


@router.post("/{session_id}/renew", openapi_extra=request_schema(WriterLeaseRenew))
async def renew(session_id: str, request: Request):
    return await service(request).renew(session_id, await parse(request, WriterLeaseRenew))


@router.get("/{session_id}")
async def get(session_id: str, request: Request,
              execution_target: str = Query(pattern=r"^[0-9a-f]{64}$"),
              account_id: str = Query(min_length=1, max_length=128),
              profile_id: str = Query(min_length=1, max_length=128),
              expected_generation: str = Query(pattern=r"^[1-9][0-9]*$"),
              broker: str = Query(min_length=1,max_length=128,pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$"), environment: Literal["PAPER", "LIVE"] = Query()):
    try:
        target = ExecutionTarget(account_id=account_id, broker=broker, environment=environment,
            profile_id=profile_id, expected_generation=int(expected_generation))
    except (ValueError, ValidationError) as exc:
        raise OptionDomainError("WRITER_REQUEST_INVALID", "A complete execution target is required.") from exc
    require(execution_target == account_key(target), "EXECUTION_TARGET_CHANGED", "Execution target hash differs.")
    return await service(request).get(session_id, target)


def emergency_service(request):
    result = getattr(request.app.state, "option_emergency_service", None)
    require(result is not None, "EMERGENCY_UNAVAILABLE", "Orders emergency service is unavailable.")
    require(not request.query_params, "WRITER_REQUEST_INVALID", "Emergency requests accept no query overrides.")
    return result


@router.post("/{session_id}/emergency-close", status_code=202)
async def emergency_close(session_id: str, request: Request):
    return await emergency_service(request).start(session_id, await parse(request, OptionEmergencyRequest))


@router.post("/{session_id}/emergency-status")
async def emergency_status(session_id: str, request: Request):
    query = await parse(request, OptionRecoveryQuery)
    require(not request.query_params, "WRITER_REQUEST_INVALID", "Emergency status accepts no query overrides.")
    writer = service(request)
    await writer._guard(query.context)
    return await writer.repository.emergency_status(query.context, session_id)
