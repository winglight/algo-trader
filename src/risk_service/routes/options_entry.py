"""Orders-only claims and current authority for prepared option entries."""

from fastapi import APIRouter, Depends, Request

from ati_shared_sdk.common.options.entry_authorization import OptionEntryClaim
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import OptionOrderGroupCommand

from .exposure import authenticate, body, reservation


router = APIRouter(prefix="/internal/options/v1/reservations", tags=["option-entry"], dependencies=[Depends(authenticate)])


def guardian(request):
    result = getattr(request.app.state, "option_guardian", None)
    require(result is not None, "PROTECTION_UNAVAILABLE", "An independent Guardian is required.")
    return result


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
