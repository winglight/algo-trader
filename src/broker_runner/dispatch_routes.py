"""Orders-only cash stock dispatch, with independent server-owned authority."""

import json

from fastapi import APIRouter, Request
from pydantic import ValidationError
from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.guarded_dispatch import StockDispatchCommand

router = APIRouter(prefix="/broker/exposure/v1", tags=["broker-admitted-dispatch"])


async def control(request, *, cancel):
    from ati_shared_sdk.common.options.stock_control import StockControlCommand
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Explicit service authentication is required.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"orders"}))
    require(not request.query_params, "CASH_CONTROL_INVALID", "Cash control does not accept overrides.")
    try:
        command = StockControlCommand.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("CASH_CONTROL_INVALID", "Expected the original admitted cash order and current context.") from exc
    service = getattr(request.app.state, "stock_control_service", None)
    require(service is not None, "CASH_CONTROL_UNAVAILABLE", "Cash order control is not configured.")
    return await (service.cancel(command) if cancel else service.observe(command))


@router.post("/stock/control/cancel")
async def cancel_stock(request: Request):
    return await control(request, cancel=True)


@router.post("/stock/control/observe")
async def observe_stock(request: Request):
    return await control(request, cancel=False)


@router.post("/stock")
async def stock(request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Explicit service authentication is required.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"orders"}))
    require(not request.query_params, "DISPATCH_REQUEST_INVALID", "Dispatch does not accept query overrides.")
    try:
        command = StockDispatchCommand.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("DISPATCH_REQUEST_INVALID", "Expected a complete strict stock dispatch request.") from exc
    service = getattr(request.app.state, "stock_dispatch_service", None)
    require(service is not None, "DISPATCH_AUTHORITY_UNAVAILABLE", "Guarded native dispatch is not configured.")
    return await service.submit(command)


async def _copilot_future(request, *, bind):
    from .copilot_conditional_dispatch import BindCommand, ConditionalDispatch, ReleaseCommand
    state = request.app.state
    auth = getattr(state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Explicit service authentication is required.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"orders"}))
    require(not request.query_params, "COPILOT_CONDITIONAL_ENTRY_INVALID", "No query overrides are accepted.")
    # Preserve validated native order decimals/epoch stamps without relaxing
    # the independent strict-canonical policy on the existing cash lane.
    def pairs(values):
        packet = {}
        for key, value in values:
            if key in packet:
                raise ValueError("duplicate key")
            packet[key] = value
        return packet

    def reject_constant(_):
        raise ValueError("non-finite numeric constant")

    try:
        body = await request.body()
        require(len(body) <= 8192, "COPILOT_CONDITIONAL_ENTRY_INVALID", "Conditional command is too large.")
        command = (BindCommand if bind else ReleaseCommand).model_validate(
            json.loads(body, object_pairs_hook=pairs, parse_constant=reject_constant))
    except (ValueError, UnicodeError) as exc:
        raise OptionDomainError("COPILOT_CONDITIONAL_ENTRY_INVALID", "Malformed conditional future command.") from exc
    service = getattr(state, "copilot_conditional_dispatch", None)
    if service is None:
        service = state.copilot_conditional_dispatch = ConditionalDispatch()
    return await (service.bind(request.app, command) if bind else service.release(request.app, command))


@router.post("/copilot/future/bind")
async def bind_copilot_future(request: Request):
    return await _copilot_future(request, bind=True)


@router.post("/copilot/future/release")
async def release_copilot_future(request: Request):
    return await _copilot_future(request, bind=False)
