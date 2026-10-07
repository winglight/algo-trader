"""Private Local option market reads, isolated from legacy symbol endpoints."""

from fastapi import APIRouter, Request
from pydantic import ValidationError

from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.market import OptionMarketQuery
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarQuery

router = APIRouter(prefix="/internal/options/v1", tags=["option-market"])


@router.post("/snapshots")
async def snapshots(request: Request):
    return await _read(request, OptionMarketQuery, "snapshot")


@router.post("/calendar")
async def calendar(request: Request):
    return await _read(request, OptionMarketCalendarQuery, "calendar")


async def _read(request, query_type, method):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Option Market needs explicit service credentials.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"options", "risk", "orders"}))
    require(not request.query_params, "MARKET_REQUEST_INVALID", "Option market requests do not accept query overrides.")
    try:
        query = query_type.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("MARKET_REQUEST_INVALID", "A complete scoped option market request is required.") from exc
    service = getattr(request.app.state, "option_market_service", None)
    require(service is not None, "OPTION_MARKET_UNAVAILABLE", "Option Market is unavailable.")
    return await getattr(service, method)(query)
