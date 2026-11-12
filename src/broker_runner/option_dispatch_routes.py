"""Orders-only normal option sends and retained-receipt recovery."""

from fastapi import APIRouter, Request
from pydantic import ValidationError
from algo_trader_broker_sdk.errors import BrokerConnectionError, BrokerContractError, BrokerCapabilityError

from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import OptionOrderGroupCommand
from ati_shared_sdk.common.options.cancel import OptionCancelCommand
from .option_cancel import GuardedOptionCancel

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
    try:
        return await (service.recover(command) if recover else service.submit(command))
    except BrokerConnectionError as exc:
        # The dispatcher already preserves any uncertain native attempt as
        # OPTION_DISPATCH_UNKNOWN. Keep pre-send failures in the typed options
        # envelope so Orders can recover the exact original command.
        from .options_routes import _log_native_read_failure
        kind = _log_native_read_failure('option_dispatch', exc)
        raise OptionDomainError('BROKER_CONNECTION_UNAVAILABLE',
            f'Broker option dispatch connection is unavailable (resource_kind={kind}).', status=503) from exc

    except BrokerContractError as exc:
        import logging
        logging.getLogger(__name__).warning('Native option dispatch contract refused: %s', str(exc))
        raise OptionDomainError('BROKER_OPTIONS_CONTRACT_INVALID', str(exc), status=502) from exc
    except BrokerCapabilityError as exc:
        raise OptionDomainError(exc.code, str(exc), status=409) from exc


@router.post("/submit")
async def submit(request: Request):
    return await dispatch(request, False)


@router.post("/receipt")
async def receipt(request: Request):
    return await dispatch(request, True)


async def cancellation(request, recover):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Cancellation requires service authentication.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"orders"}))
    require(not request.query_params, "DISPATCH_REQUEST_INVALID", "Cancellation accepts no query overrides.")
    try:
        command = OptionCancelCommand.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("DISPATCH_REQUEST_INVALID", "An exact cancellation command is required.") from exc
    dispatch = getattr(request.app.state, "option_dispatch_service", None)
    require(dispatch is not None, "OPTION_DISPATCH_UNAVAILABLE", "Option dispatch storage is unavailable.")
    service = GuardedOptionCancel(dispatch)
    return await (service.recover(command) if recover else service.submit(command))


@router.post("/cancel")
async def cancel(request: Request):
    return await cancellation(request, False)


@router.post("/cancel-receipt")
async def cancel_receipt(request: Request):
    return await cancellation(request, True)
