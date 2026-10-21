"""Orders-only shared account admission; no public budget or proof overrides."""

from typing import Literal

from fastapi import APIRouter, Depends, Path, Query, Request
from pydantic import ValidationError

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.exposure import ExposureCommit, ExposureRelease, ExposureReserve, ExposureReflect
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.guarded_dispatch import StockDispatchCommand


async def authenticate(request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    if auth is None:
        raise OptionDomainError("SERVICE_AUTH_UNCONFIGURED", "Explicit service authentication is required.", status=503)
    return auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"orders"}))


router = APIRouter(prefix="/internal/exposure/v1/reservations", tags=["account-exposure"], dependencies=[Depends(authenticate)])
dispatch_router = APIRouter(prefix="/internal/exposure/v1/dispatch", tags=["account-exposure-dispatch"])
activation_router = APIRouter(prefix="/internal/exposure/v1/accounts", tags=["account-admission"])


def limits_auth(request: Request):
    auth = getattr(request.app.state, 'options_service_auth', None)
    require(auth is not None, 'SERVICE_AUTH_UNCONFIGURED', 'Explicit service authentication is required.')
    return auth.authenticate(request.headers.get('authorization'), allowed=frozenset({'options'}))


def limit_context(request: Request, execution_target: str = Query(pattern=r'^[0-9a-f]{64}$'),
                  account_id: str = Query(min_length=1, max_length=128), profile_id: str = Query(min_length=1, max_length=128),
                  expected_generation: str = Query(pattern=r'^[1-9][0-9]*$', max_length=16),
                  broker: str = Query(min_length=1,max_length=128,pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$"), environment: Literal['PAPER','LIVE'] = Query()):
    fields = {'execution_target','account_id','profile_id','expected_generation','broker','environment'}
    require(set(request.query_params) == fields and all(len(request.query_params.getlist(k)) == 1 for k in fields),
        'EXPOSURE_REQUEST_INVALID', 'One complete execution context is required.')
    target = ExecutionTarget(account_id=account_id, profile_id=profile_id, expected_generation=int(expected_generation),
        broker=broker, environment=environment)
    require(account_key(target) == execution_target, 'EXECUTION_TARGET_CHANGED', 'Execution context hash differs.')
    return target


@activation_router.get('/limits', dependencies=[Depends(limits_auth)])
async def read_account_limits(request: Request, target=Depends(limit_context)):
    return (await service(request).repository.account_limits(target)).model_dump(mode='json')


@activation_router.get('/readiness', dependencies=[Depends(limits_auth)])
async def read_account_readiness(request: Request,target=Depends(limit_context)):
    activation = getattr(request.app.state,'account_admission_activation',None)
    require(activation is not None,'ADMISSION_WRITERS_INCOMPLETE','Risk readiness is not configured.')
    return (await activation.readiness(target)).model_dump(mode='json')


@activation_router.post('/limits', dependencies=[Depends(limits_auth)])
async def save_account_limits(request: Request):
    from ati_shared_sdk.common.options.account_limits import AccountLimitsUpdate
    return (await service(request).repository.update_account_limits(await body(request, AccountLimitsUpdate))).model_dump(mode='json')


@activation_router.post("/activate")
async def activate_account(request: Request):
    from ati_shared_sdk.common.options.admission_activation import AccountAdmissionActivate
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Explicit service authentication is required.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"options"}))
    activation = getattr(request.app.state, "account_admission_activation", None)
    require(activation is not None, "ADMISSION_WRITERS_INCOMPLETE", "Risk account activation is not configured.")
    return (await activation.activate(await body(request, AccountAdmissionActivate))).model_dump(mode="json")


@activation_router.post('/reconcile', dependencies=[Depends(limits_auth)])
async def reconcile_account_context(request: Request):
    from ati_shared_sdk.common.options.admission_activation import AccountAdmissionActivate
    activation = getattr(request.app.state,'account_admission_activation',None)
    require(activation is not None,'ADMISSION_WRITERS_INCOMPLETE','Risk account reconciliation is not configured.')
    return (await activation.reconcile(await body(request,AccountAdmissionActivate))).model_dump(mode='json')


@dispatch_router.post("/authorize")
async def authorize_dispatch(request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    if auth is None:
        raise OptionDomainError("SERVICE_AUTH_UNCONFIGURED", "Explicit service authentication is required.", status=503)
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"broker-runner"}))
    return await service(request).authorize_dispatch(await body(request, StockDispatchCommand))


def service(request):
    result = getattr(request.app.state, "exposure_service", None)
    if result is None:
        raise OptionDomainError("EXPOSURE_STORAGE_UNAVAILABLE", "Shared admission storage is unavailable.", status=503)
    return result


async def body(request, model):
    require(not request.query_params, "EXPOSURE_REQUEST_INVALID", "Admission commands do not accept query overrides.")
    try:
        return model.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("EXPOSURE_REQUEST_INVALID", "Command does not match the strict admission contract.") from exc


def identity(reservation_id: str = Path(min_length=1, max_length=128)):
    require(reservation_id == reservation_id.strip(), "EXPOSURE_REQUEST_INVALID", "Reservation identity must be canonical.")
    return reservation_id


@router.post("")
async def reserve(request: Request):
    return await service(request).reserve(await body(request, ExposureReserve))


@router.post("/{reservation_id}/claim")
async def claim(request: Request, reservation_id: str = Depends(identity)):
    return await service(request).claim(reservation_id, await body(request, ExposureCommit))


@router.post("/{reservation_id}/adjust")
async def adjust(request: Request, reservation_id: str = Depends(identity)):
    from ati_shared_sdk.common.options.exposure import ExposureAdjust
    return await service(request).adjust(reservation_id, await body(request, ExposureAdjust))


@router.post("/{reservation_id}/release")
async def release(request: Request, reservation_id: str = Depends(identity)):
    return await service(request).release(reservation_id, await body(request, ExposureRelease))


@router.post("/{reservation_id}/reflect")
async def reflect(request: Request, reservation_id: str = Depends(identity)):
    return await service(request).reflect(reservation_id, await body(request, ExposureReflect))


@router.get("/{reservation_id}")
async def reservation(request: Request, reservation_id: str = Depends(identity),
                      execution_target: str = Query(pattern=r"^[0-9a-f]{64}$"),
                      account_id: str = Query(min_length=1, max_length=128),
                      profile_id: str = Query(min_length=1, max_length=128),
                      expected_generation: str = Query(pattern=r"^[1-9][0-9]*$", max_length=16),
                      broker: str = Query(min_length=1,max_length=128,pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$"), environment: Literal["PAPER", "LIVE"] = Query()):
    fields = {"execution_target", "account_id", "profile_id", "expected_generation", "broker", "environment"}
    require(set(request.query_params) == fields and all(len(request.query_params.getlist(key)) == 1 for key in fields)
            and not await request.body(), "EXPOSURE_REQUEST_INVALID", "Exactly one complete execution context is required.")
    try:
        target = ExecutionTarget(account_id=account_id, broker=broker, environment=environment,
            profile_id=profile_id, expected_generation=int(expected_generation))
    except (ValidationError, ValueError) as exc:
        raise OptionDomainError("EXPOSURE_REQUEST_INVALID", "A complete execution target is required.") from exc
    require(account_key(target) == execution_target, "EXECUTION_TARGET_CHANGED", "Account and execution target hash differ.")
    return await service(request).get(reservation_id, target)
