"""Account-only complete ownership query; callers cannot supply financial facts."""

from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import ValidationError

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget


async def authenticate(request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    if auth is None:
        raise OptionDomainError("SERVICE_AUTH_UNCONFIGURED", "Explicit service authentication is required.", status=503)
    return auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"account"}))


router = APIRouter(prefix="/internal/options/v1/ownership", tags=["option-ownership"], dependencies=[Depends(authenticate)])


@router.get("")
async def snapshot(request: Request,
                   execution_target: str = Query(pattern=r"^[0-9a-f]{64}$"),
                   account_id: str = Query(min_length=1, max_length=128),
                   profile_id: str = Query(min_length=1, max_length=128),
                   expected_generation: str = Query(pattern=r"^[1-9][0-9]*$", max_length=16),
                   broker: str = Query(min_length=1,max_length=128,pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$"), environment: Literal["PAPER", "LIVE"] = Query()):
    fields = {"execution_target", "account_id", "profile_id", "expected_generation", "broker", "environment"}
    require(set(request.query_params) == fields and all(len(request.query_params.getlist(key)) == 1 for key in fields)
            and not await request.body(), "OWNERSHIP_REQUEST_INVALID", "Only one explicit execution context is accepted.")
    try:
        target = ExecutionTarget(account_id=account_id, broker=broker, environment=environment,
            profile_id=profile_id, expected_generation=int(expected_generation))
    except (ValueError, ValidationError) as exc:
        raise OptionDomainError("OWNERSHIP_REQUEST_INVALID", "A complete execution context is required.") from exc
    require(account_key(target) == execution_target, "EXECUTION_TARGET_CHANGED", "Account and execution target hash differ.")
    service = getattr(request.app.state, "option_ownership_service", None)
    if service is None:
        raise OptionDomainError("OWNERSHIP_STORAGE_UNAVAILABLE", "Orders ownership storage is unavailable.", status=503)
    return await service.option_ownership(target)
