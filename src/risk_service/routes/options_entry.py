"""Orders-only claims and current authority for prepared option entries."""

from fastapi import APIRouter, Depends, Request

from ati_shared_sdk.common.options.entry_authorization import OptionEntryClaim
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import OptionOrderGroupCommand

from .exposure import authenticate, body, reservation


router = APIRouter(prefix="/internal/options/v1/reservations", tags=["option-entry"], dependencies=[Depends(authenticate)])


def guardian(request):
    result = getattr(request.app.state, "option_guardian", None)
    require(result is not None, "PROTECTION_UNAVAILABLE", "An independent Guardian is required.")
    return result


from typing import Literal
from pydantic import BaseModel,ConfigDict,Field

class CopilotAssessmentRequest(BaseModel):
    model_config=ConfigDict(extra='forbid',populate_by_name=True)
    request:OptionEntryRequest
    event_type:Literal['ORDER_INTENT','ORDER_EVENT']=Field(alias='eventType')
    event_key:str|None=Field(None,alias='eventKey',max_length=191)
    order_ids:list[int]=Field(default_factory=list,alias='orderIds',max_length=16)
    event_data:dict=Field(default_factory=dict,alias='eventData')

@router.post('/copilot-assessment')
async def copilot_assessment(request:Request):
    from ..option_copilot import assess
    value=await body(request,CopilotAssessmentRequest)
    from ati_shared_sdk.common.copilot_assessments import canonical
    require(len(canonical(value.event_data).encode())<=65536,'ASSESSMENT_EVENT_TOO_LARGE','Native event evidence must not exceed 64 KiB.')
    return await assess(entry_service(request),value.request,event_type=value.event_type,event_key=value.event_key,order_ids=value.order_ids,event_data=value.event_data)


@router.post("/authorize-dispatch")
async def authorize_dispatch(request: Request):
    return await guardian(request).entry_authority(await body(request, OptionOrderGroupCommand))


@router.post("/{reservation_id}/claim")
async def claim(reservation_id: str, request: Request):
    payload = await body(request, OptionEntryClaim)
    require(payload.command.order_group.reservation_id == reservation_id,
            "ENTRY_CLAIM_INVALID", "Reservation URL differs from the exact opening command.")
    return await guardian(request).entry_authority(payload.command, expected_version=payload.expected_version)


# Same scoped read and shared Risk ledger as legacy admission; the mutation
# above alone accepts options and requires the retained PREPARED command.
router.add_api_route("/{reservation_id}", reservation, methods=["GET"])


async def options_only(request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Entry preparation requires explicit service authentication.")
    return auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"options"}))


preparation_router = APIRouter(prefix="/internal/options/v1", tags=["option-preparation"], dependencies=[Depends(options_only)])


def entry_service(request):
    result = getattr(request.app.state, "option_entry_service", None)
    require(result is not None, "ENTRY_INPUTS_UNAVAILABLE", "Risk entry evaluation is unavailable.")
    return result


@preparation_router.post("/evaluations")
async def evaluate(request: Request):
    return await entry_service(request).evaluate(await body(request, OptionEntryRequest))


@preparation_router.post('/plan-preparations')
async def review_preparation(request: Request):
    from ..plan_preparation import review_preparation as review
    return await review(entry_service(request),await body(request,OptionEntryRequest))


@preparation_router.post('/broker-previews')
async def broker_plan_preview(request:Request):
    from ..broker_plan_preview import preview_plan
    return await preview_plan(entry_service(request),await body(request,OptionEntryRequest))


@preparation_router.post("/reservations")
async def prepare(request: Request):
    return await entry_service(request).prepare(await body(request, OptionEntryRequest))


@preparation_router.post("/entry-replacements")
async def replace_entry(request: Request):
    from ati_shared_sdk.common.options.reprice import OptionEntryReplacementRequest
    return await entry_service(request).replace(await body(request, OptionEntryReplacementRequest))


@preparation_router.post("/entry-preparations")
async def prepare_outcome(request: Request):
    return await entry_service(request).outcome(await body(request, OptionEntryRequest))


@preparation_router.post("/entry-preparations/cancel")
async def cancel_preparation(request: Request):
    return await entry_service(request).outcome(await body(request, OptionEntryRequest), cancel=True)


@preparation_router.post('/entry-preparations/retire-expired-unsent')
async def retire_expired_unsent(request: Request):
    return await entry_service(request).retire_expired_unsent(await body(request,OptionEntryRequest))
