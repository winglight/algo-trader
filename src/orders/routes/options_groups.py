"""Normal option group admission; broker dispatch is a separate durable step."""

from fastapi import APIRouter, Request
from pydantic import ValidationError

from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import OptionOrderGroupCommand
from ati_shared_sdk.common.options.cancel import OptionCancelRequest, OptionCancelCommand

router = APIRouter(prefix="/internal/options/v1/order-groups", tags=["option-groups"])


@router.post("/confirmed-open", status_code=202)
async def confirmed_open(request: Request):
    import os
    from ati_shared_sdk.common.options.confirmed_open import ConfirmedOptionOpen
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Opening commands require service authentication.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"options"}))
    require(os.getenv("ATI_OPTIONS_CONFIRMED_OPEN_ENABLED", "").strip().lower() == "true",
            "CONFIRMED_OPEN_UNAVAILABLE", "The confirmed limit transport is disabled.")
    require(not request.query_params, "ORDER_COMMAND_INVALID", "Commands do not accept query overrides.")
    try:
        command = ConfirmedOptionOpen.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("ORDER_COMMAND_INVALID", "A confirmed direct option plan is required.") from exc
    service = getattr(request.app.state, "option_group_service", None)
    require(service is not None, "ORDER_STORAGE_UNAVAILABLE", "Group storage is unavailable.")
    return await service.accept_confirmed_open(command)


@router.post('/prove-unaccepted-close')
async def prove_unaccepted_close(request: Request):
    from ..options_unaccepted_close import prove
    auth = getattr(request.app.state, 'options_service_auth', None)
    require(auth is not None, 'SERVICE_AUTH_UNCONFIGURED', 'Close recovery requires service authentication.')
    auth.authenticate(request.headers.get('authorization'), allowed=frozenset({'risk'}))
    require(not request.query_params, 'ORDER_COMMAND_INVALID', 'Close recovery accepts no query overrides.')
    try:
        command = OptionOrderGroupCommand.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError('ORDER_COMMAND_INVALID', 'An exact expired close command is required.') from exc
    service = request.app.state.option_group_service
    await service.guard.guard(command.order_group.execution_target)
    return await prove(service, command)


@router.post("/authorize-cancel")
async def authorize_cancel(request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Cancel authorization requires service authentication.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"broker-runner"}))
    require(not request.query_params, "ORDER_COMMAND_INVALID", "Cancellation accepts no query overrides.")
    try:
        command = OptionCancelCommand.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("ORDER_COMMAND_INVALID", "A complete cancellation command is required.") from exc
    service = getattr(request.app.state, "option_group_service", None)
    require(service is not None, "ORDER_STORAGE_UNAVAILABLE", "Group storage is unavailable.")
    return await service.authorize_cancel(command)


@router.post("/{group_id}/replace", status_code=202)
async def replace(group_id: str, request: Request):
    from ati_shared_sdk.common.options.reprice import OptionReplaceRequest
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Repricing requires service authentication.")
    issuer = auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"risk", "options"}))
    require(not request.query_params, "ORDER_COMMAND_INVALID", "Repricing accepts no query overrides.")
    try:
        command = OptionReplaceRequest.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("ORDER_COMMAND_INVALID", "An exact replacement price request is required.") from exc
    service = getattr(request.app.state, "option_group_service", None)
    require(service is not None, "ORDER_STORAGE_UNAVAILABLE", "Group storage is unavailable.")
    return await service.replace(group_id, command, issuer=issuer)


@router.post("/{group_id}/cancel", status_code=202)
async def cancel(group_id: str, request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Cancellation requires service authentication.")
    issuer = auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"risk", "options"}))
    require(not request.query_params, "ORDER_COMMAND_INVALID", "Cancellation accepts no query overrides.")
    try:
        command = OptionCancelRequest.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("ORDER_COMMAND_INVALID", "A complete cancellation request is required.") from exc
    service = getattr(request.app.state, "option_group_service", None)
    require(service is not None, "ORDER_STORAGE_UNAVAILABLE", "Group storage is unavailable.")
    return await service.cancel(group_id, command, issuer=issuer)


@router.post("/{group_id}/confirmed-reprice/{operation}")
async def confirmed_reprice(group_id: str, operation: str, request: Request):
    from ati_shared_sdk.common.options.reprice import OptionReplaceRequest
    from ..options_reprice import finish_confirmed_open
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Repricing requires service authentication.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"options"}))
    require(operation in {"finish", "abandon"} and not request.query_params,
        "ORDER_COMMAND_INVALID", "Only exact finish or abandon operations are supported.")
    try:
        command = OptionReplaceRequest.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("ORDER_COMMAND_INVALID", "An exact replacement price request is required.") from exc
    service = getattr(request.app.state, "option_group_service", None)
    terminal = getattr(request.app.state, "option_terminal_service", None)
    require(service is not None, "ORDER_STORAGE_UNAVAILABLE", "Group storage is unavailable.")
    return await finish_confirmed_open(service.repository, getattr(terminal, "ownership", None),
        getattr(terminal, "account", None), group_id, command, adapter=service._adapter_identity,
        abandon=operation == "abandon")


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
