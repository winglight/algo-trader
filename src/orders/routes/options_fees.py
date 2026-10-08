"""Private fee review port; the Local user enters through Options."""

from fastapi import APIRouter, Request
from pydantic import ValidationError

from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.fee_allocation import PendingFeeQuery, FeeAllocationRequest

router = APIRouter(prefix="/internal/options/v1/fees", tags=["option-fees"])


async def invoke(request, model, method):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Fee reviews require service authentication.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"options"}))
    require(not request.query_params, "FEE_ALLOCATION_INVALID", "Fee review accepts no query overrides.")
    try:
        body = model.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("FEE_ALLOCATION_INVALID", "An exact scoped fee review request is required.") from exc
    service = getattr(request.app.state, "option_fee_review_service", None)
    require(service is not None, "ACCOUNT_FEE_UNAVAILABLE", "Fee review is unavailable.")
    return await getattr(service, method)(body)


@router.post("/query")
async def query(request: Request):
    return await invoke(request, PendingFeeQuery, "query")


@router.post("/allocate")
async def allocate(request: Request):
    return await invoke(request, FeeAllocationRequest, "allocate")
