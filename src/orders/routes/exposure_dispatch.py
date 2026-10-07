"""Only Runner can request fresh proof of a persisted Orders send."""

from fastapi import APIRouter, Request
from pydantic import ValidationError
from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.guarded_dispatch import StockDispatchCommand

router = APIRouter(prefix="/internal/exposure/v1/orders", tags=["order-dispatch"])


@router.post("/readiness")
async def readiness(request: Request):
    from ati_shared_sdk.common.options.models import ExecutionTarget
    from ..admission_readiness import admission_readiness
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Explicit service authentication is required.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"risk"}))
    require(not request.query_params, "ADMISSION_REQUEST_INVALID", "Readiness does not accept overrides.")
    try:
        target = ExecutionTarget.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("ADMISSION_REQUEST_INVALID", "A complete execution context is required.") from exc
    return (await admission_readiness(request.app.state, target)).model_dump(mode="json")


@router.post("/authorize")
async def authorize(request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Explicit service authentication is required.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"broker-runner"}))
    require(not request.query_params, "DISPATCH_REQUEST_INVALID", "Dispatch proof queries do not accept overrides.")
    try:
        command = StockDispatchCommand.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("DISPATCH_REQUEST_INVALID", "Expected a complete strict stock dispatch request.") from exc
    repository = getattr(request.app.state, "exposure_dispatch_repository", None)
    guard = getattr(request.app.state, "exposure_dispatch_guard", None)
    require(repository is not None and guard is not None, "EXPOSURE_ADMISSION_UNAVAILABLE", "Dispatch storage and current connection guard are required.")
    await guard.guard(command.context)
    result = await repository.authorize_dispatch(command)
    await guard.guard(command.context)
    return result
