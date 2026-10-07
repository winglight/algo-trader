"""Normal option group admission; broker dispatch is a separate durable step."""

from fastapi import APIRouter, Request
from pydantic import ValidationError

from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import OptionOrderGroupCommand

router = APIRouter(prefix="/internal/options/v1/order-groups", tags=["option-groups"])


@router.post("/authorize-dispatch")
async def authorize_dispatch(request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Dispatch requires service authentication.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"broker-runner"}))
    require(not request.query_params, "ORDER_COMMAND_INVALID", "Dispatch does not accept query overrides.")
    try:
        command = OptionOrderGroupCommand.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("ORDER_COMMAND_INVALID", "A complete group command is required.") from exc
    service = getattr(request.app.state, "option_group_service", None)
    require(service is not None, "ORDER_STORAGE_UNAVAILABLE", "Group storage is unavailable.")
    return await service.authorize_dispatch(command)


@router.post("", status_code=202)
async def create(request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Group commands require service authentication.")
    issuer = auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"risk", "options"}))
    require(not request.query_params, "ORDER_COMMAND_INVALID", "Commands do not accept query overrides.")
    try:
        command = OptionOrderGroupCommand.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("ORDER_COMMAND_INVALID", "A complete typed group command is required.") from exc
    service = getattr(request.app.state, "option_group_service", None)
    require(service is not None, "ORDER_STORAGE_UNAVAILABLE", "Group storage is unavailable.")
    return await service.accept_open(command) if issuer == "options" else await service.accept_close(command)
