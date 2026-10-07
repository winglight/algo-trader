"""Orders-only normal option sends and retained-receipt recovery."""

from fastapi import APIRouter, Request
from pydantic import ValidationError

from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import OptionOrderGroupCommand

router = APIRouter(prefix="/broker/options/v1/orders", tags=["broker-option-dispatch"])


async def dispatch(request, recover):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Option sends require service authentication.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"orders"}))
    require(not request.query_params, "DISPATCH_REQUEST_INVALID", "Dispatch does not accept query overrides.")
    try:
        command = OptionOrderGroupCommand.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("DISPATCH_REQUEST_INVALID", "A complete exact group command is required.") from exc
    service = getattr(request.app.state, "option_dispatch_service", None)
    require(service is not None, "OPTION_DISPATCH_UNAVAILABLE", "Option dispatch storage is unavailable.")
    return await (service.recover(command) if recover else service.submit(command))


@router.post("/submit")
async def submit(request: Request):
    return await dispatch(request, False)


@router.post("/receipt")
async def receipt(request: Request):
    return await dispatch(request, True)
