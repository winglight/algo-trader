"""Private protection controls; preparation and financial evidence are internal."""

from typing import Literal
from time import perf_counter

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from pydantic import ValidationError

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.protection import ProtectionCloseRequest, ProtectionHoldingRevision, ProtectionTighten
from ati_shared_sdk.common.options.trail_mode import ProtectionTrailToggle

from .exposure import body, limit_context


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


@router.post("/confirmed-open")
async def track_confirmed_open(request: Request):
    from ati_shared_sdk.common.options.confirmed_open import ConfirmedOptionOpen
    guardian = getattr(request.app.state, "option_guardian", None)
    require(guardian is not None, "PROTECTION_UNAVAILABLE", "Guardian is unavailable.")
    return await guardian.track_confirmed_open(await body(request, ConfirmedOptionOpen))


@router.get("/{session_id}")
async def get(request: Request, session_id: str = Depends(identity),
              execution_target: str = Query(pattern=r"^[0-9a-f]{64}$"),
              account_id: str = Query(min_length=1, max_length=128), profile_id: str = Query(min_length=1, max_length=128),
              expected_generation: str = Query(pattern=r"^[1-9][0-9]*$", max_length=16),
              broker: str = Query(min_length=1,max_length=128,pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$"), environment: Literal["PAPER", "LIVE"] = Query()):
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


@router.get('/{session_id}/archive')
async def closed_archive(request: Request, session_id: str = Depends(identity),
        target: ExecutionTarget = Depends(limit_context)):
    require(not await request.body(),'PROTECTION_REQUEST_INVALID','Archive reads accept only the exact execution context query.')
    return await repository(request).closed_archive(session_id,target)


@router.get('/{session_id}/close-authority')
async def close_authority(request: Request, response: Response, session_id: str = Depends(identity),
        target: ExecutionTarget = Depends(limit_context)):
    require(not await request.body(), 'PROTECTION_REQUEST_INVALID', 'Authority reads accept only the exact context query.')
    started = perf_counter()
    result = await repository(request).close_authority(session_id, target, read_id=request.headers.get('X-Request-ID'))
    # A slow HTTP caller can distinguish a fast handler even when Risk emits no slow log.
    response.headers['Server-Timing'] = f'close_authority;dur={(perf_counter()-started)*1000:.1f}'
    return result


def close_authority_projection(details):
    # This is a current authenticated projection, never a new permit. Keep
    # every field consumed by Orders' unchanged admission/send checks. The
    # full ledger, entry proof and account history remain in Risk storage.
    from ..options_protection import close_authority_projection as project
    return project(details)


@router.post("/{session_id}/tighten")
async def tighten(request: Request, session_id: str = Depends(identity)):
    return await repository(request).change(session_id, await body(request, ProtectionTighten))


@router.post("/{session_id}/trail-mode")
async def set_trail(request: Request, session_id: str = Depends(identity)):
    return await repository(request).set_trail(session_id, await body(request, ProtectionTrailToggle))


@router.post('/{session_id}/holding-revision')
async def revise_holding(request: Request, session_id: str = Depends(identity)):
    guardian = getattr(request.app.state,'option_guardian',None)
    require(guardian is not None and guardian.market is not None,'PROTECTION_UNAVAILABLE','Guardian calendar is unavailable.')
    return await repository(request).revise_holding(session_id,await body(request,ProtectionHoldingRevision),guardian.market.calendar)


@router.post("/{session_id}/close-requests", status_code=202)
async def close(request: Request, session_id: str = Depends(identity)):
    details = await repository(request).change(session_id, await body(request, ProtectionCloseRequest))
    guardian = getattr(request.app.state, 'option_guardian', None)
    if guardian is not None:
        # The request has committed. Wake its existing actor without waiting
        # for a complete account refresh or delaying the acknowledgement.
        guardian.wake_exit(details)
    return details


@router.post("/{session_id}/replace/{group_id}", status_code=202)
async def replace_close(group_id: str, request: Request, session_id: str = Depends(identity)):
    from ati_shared_sdk.common.options.reprice import OptionReplaceRequest
    command = await body(request, OptionReplaceRequest)
    details = await repository(request).get(session_id, command.context)
    known = {item.order_group.order_group_id for item in details.orders_evidence.groups} if details.orders_evidence else set()
    if details.close_authorization is not None:
        known.add(details.close_authorization.command.order_group.order_group_id)
    require(group_id in known, "PROTECTION_SCOPE_CONFLICT", "The closing group belongs to another protection session.")
    guardian = getattr(request.app.state, "option_guardian", None)
    require(guardian is not None, "PROTECTION_UNAVAILABLE", "Guardian is unavailable.")
    return await guardian._orders().replace_group(group_id, command)


@router.post('/{session_id}/cancel-close/{group_id}')
async def cancel_active_close(group_id: str, request: Request, session_id: str = Depends(identity)):
    from ati_shared_sdk.common.options.cancel import OptionCancelRequest
    result = await repository(request).request_close_cancel(session_id, group_id, await body(request, OptionCancelRequest))
    guardian = getattr(request.app.state, 'option_guardian', None)
    if guardian is not None:
        guardian.wake_exit(result)
    return result


@router.post('/{session_id}/overnight-review')
async def overnight_review(request: Request, session_id: str = Depends(identity)):
    target = await body(request, ExecutionTarget)
    guardian = getattr(request.app.state, 'option_guardian', None)
    require(guardian is not None, 'PROTECTION_UNAVAILABLE', 'Guardian is unavailable.')
    from ..options_overnight import review
    return await review(guardian, await repository(request).get(session_id, target))


@router.post('/{session_id}/overnight-approval')
async def overnight_approval(request: Request, session_id: str = Depends(identity)):
    from ati_shared_sdk.common.options.protection import ProtectionCarryApproval
    return await repository(request).approve_overnight(session_id, await body(request, ProtectionCarryApproval))
