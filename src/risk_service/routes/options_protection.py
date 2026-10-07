"""Private protection controls; preparation and financial evidence are internal."""

from typing import Literal

from fastapi import APIRouter, Depends, Path, Query, Request
from pydantic import ValidationError

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.protection import ProtectionCloseRequest, ProtectionTighten

from .exposure import body


async def authenticate(request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Protection requires service authentication.")
    return auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"options", "orders"}) if request.method == "GET" else frozenset({"options"}))


router = APIRouter(prefix="/internal/options/v1/protection-sessions", tags=["option-protection"], dependencies=[Depends(authenticate)])


def repository(request):
    result = getattr(request.app.state, "option_protection_repository", None)
    require(result is not None, "PROTECTION_STORAGE_UNAVAILABLE", "Protection storage is unavailable.")
    return result


def identity(session_id: str = Path(min_length=1, max_length=128)):
    return session_id


@router.get("/{session_id}")
async def get(request: Request, session_id: str = Depends(identity),
              execution_target: str = Query(pattern=r"^[0-9a-f]{64}$"),
              account_id: str = Query(min_length=1, max_length=128), profile_id: str = Query(min_length=1, max_length=128),
              expected_generation: str = Query(pattern=r"^[1-9][0-9]*$", max_length=16),
              broker: Literal["ALPACA", "IBKR"] = Query(), environment: Literal["PAPER", "LIVE"] = Query()):
    fields = {"execution_target", "account_id", "profile_id", "expected_generation", "broker", "environment"}
    require(set(request.query_params) == fields and all(len(request.query_params.getlist(key)) == 1 for key in fields)
            and not await request.body(), "PROTECTION_REQUEST_INVALID", "Exactly one execution context is required.")
    try:
        target = ExecutionTarget(account_id=account_id, broker=broker, environment=environment, profile_id=profile_id,
                                 expected_generation=int(expected_generation))
    except (ValidationError, ValueError) as exc:
        raise OptionDomainError("PROTECTION_REQUEST_INVALID", "A complete execution context is required.") from exc
    require(account_key(target) == execution_target, "EXECUTION_TARGET_CHANGED", "Execution target hash differs.")
    return await repository(request).get(session_id, target)


@router.post("/{session_id}/tighten")
async def tighten(request: Request, session_id: str = Depends(identity)):
    return await repository(request).change(session_id, await body(request, ProtectionTighten))


@router.post("/{session_id}/close-requests", status_code=202)
async def close(request: Request, session_id: str = Depends(identity)):
    return await repository(request).change(session_id, await body(request, ProtectionCloseRequest))
