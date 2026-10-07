"""Risk-only protection snapshot from the existing Orders financial authority."""

from fastapi import APIRouter, Request
from pydantic import ValidationError

from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.protection import ProtectionOrdersQuery, ProtectionTerminalRequest, ProtectionReplacementRequest

router = APIRouter(prefix="/internal/options/v1/order-groups", tags=["option-protection-evidence"])


@router.post("/protection-snapshot")
async def snapshot(request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Protection evidence requires service authentication.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"risk"}))
    require(not request.query_params, "PROTECTION_REQUEST_INVALID", "Protection snapshot does not accept query overrides.")
    try:
        query = ProtectionOrdersQuery.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("PROTECTION_REQUEST_INVALID", "A complete protection scope is required.") from exc
    service = getattr(request.app.state, "option_ownership_service", None)
    require(service is not None, "OWNERSHIP_STORAGE_UNAVAILABLE", "Orders ownership service is unavailable.")
    return await service.protection_snapshot(query)


@router.post("/terminal-reconciliation")
async def reconcile(request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Terminal reconciliation requires service authentication.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"risk"}))
    require(not request.query_params, "PROTECTION_REQUEST_INVALID", "Reconciliation accepts no query overrides.")
    try:
        command = ProtectionTerminalRequest.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("PROTECTION_REQUEST_INVALID", "A complete protection scope and writer are required.") from exc
    service = getattr(request.app.state, "option_terminal_service", None)
    require(service is not None, "TERMINAL_RECONCILIATION_UNAVAILABLE", "Orders terminal reconciliation is unavailable.")
    return await service.reconcile(command)


@router.post("/replacement-reconciliation")
async def replacement(request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Replacement reconciliation requires service authentication.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"risk"}))
    require(not request.query_params, "PROTECTION_REQUEST_INVALID", "Replacement accepts no query overrides.")
    try:
        command = ProtectionReplacementRequest.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("PROTECTION_REQUEST_INVALID", "An exact prior group and Guardian scope are required.") from exc
    service = getattr(request.app.state, "option_terminal_service", None)
    require(service is not None, "TERMINAL_RECONCILIATION_UNAVAILABLE", "Orders reconciliation is unavailable.")
    return await service.replacement(command)
