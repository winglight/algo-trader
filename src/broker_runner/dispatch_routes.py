"""Orders-only cash stock dispatch, with independent server-owned authority."""

from fastapi import APIRouter, Request
from pydantic import ValidationError
from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.guarded_dispatch import StockDispatchCommand

router = APIRouter(prefix="/broker/exposure/v1", tags=["broker-admitted-dispatch"])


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
