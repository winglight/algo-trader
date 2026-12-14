"""Only Runner can request fresh proof of a persisted Orders send."""

from fastapi import APIRouter, Request
from pydantic import ValidationError
from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.guarded_dispatch import StockDispatchCommand

router = APIRouter(prefix="/internal/exposure/v1/orders", tags=["order-dispatch"])


async def cash_control(request, *, terminal, reflection=False):
    from ati_shared_sdk.common.options.stock_control import StockControlCommand, StockTerminalQuery
    from ..options_lease_service import current_execution_target
    from ..stock_control import CashControlRepository
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Explicit service authentication is required.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"risk" if terminal else "broker-runner"}))
    require(not request.query_params, "CASH_CONTROL_INVALID", "Cash control proof does not accept overrides.")
    try:
        command = (StockTerminalQuery if terminal else StockControlCommand).model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("CASH_CONTROL_INVALID", "A complete original order scope is required.") from exc
    dispatch = getattr(request.app.state, "exposure_dispatch_repository", None)
    guard = getattr(request.app.state, "exposure_dispatch_guard", None)
    require(dispatch is not None and guard is not None, "CASH_CONTROL_UNAVAILABLE", "Cash control and connection guard are required.")
    # Terminal proofs are immutable local records. The active connection still
    # has to match the financial account and profile while the proof is read.
    active = await current_execution_target(guard, command.context) if terminal else command.context
    await guard.guard(active)
    repository = CashControlRepository(dispatch)
    if reflection:
        from ..stock_reflection import CashReflectionRepository
        result = await CashReflectionRepository(dispatch).reflection(command)
    else:
        result = await (repository.terminal(command) if terminal else repository.authorize(command))
    await guard.guard(active)
    return result


@router.post("/authorize-cancel")
async def authorize_cash_cancel(request: Request):
    return await cash_control(request, terminal=False)


@router.post("/terminal-evidence")
async def cash_terminal(request: Request):
    return await cash_control(request, terminal=True)


@router.post("/reflection-evidence")
async def cash_reflection(request: Request):
    return await cash_control(request, terminal=True, reflection=True)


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


async def cash_ownership(request, *, flat=False):
    from ati_shared_sdk.common.options.cash_reduction import CashReductionQuery, CashFlatQuery
    from ..cash_reduction import CashReductionRepository
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Explicit service authentication is required.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"risk"}))
    require(not request.query_params, "CASH_OWNERSHIP_INVALID", "Closing proof does not accept overrides.")
    try:
        query = (CashFlatQuery if flat else CashReductionQuery).model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("CASH_OWNERSHIP_INVALID", "A complete closing allocation reference is required.") from exc
    dispatch = getattr(request.app.state, "exposure_dispatch_repository", None)
    guard = getattr(request.app.state, "exposure_dispatch_guard", None)
    require(dispatch is not None and guard is not None, "CASH_OWNERSHIP_UNAVAILABLE", "Closing ownership is unavailable.")
    await guard.guard(query.context)
    if flat:
        from ..cash_flat import CashFlatRepository
        result = await CashFlatRepository(dispatch).flat(query)
    else:
        result = await CashReductionRepository(dispatch).proof(query)
    await guard.guard(query.context)
    return result


@router.post("/reduction-evidence")
async def reduction_evidence(request: Request):
    return await cash_ownership(request)


@router.post("/flat-evidence")
async def flat_evidence(request: Request):
    return await cash_ownership(request, flat=True)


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
