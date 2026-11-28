"""Private Local option market reads, isolated from legacy symbol endpoints."""

from fastapi import APIRouter, Request
from pydantic import ValidationError
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import (
    OptionScope, OptionContractQuery, QualificationRequest, OptionHistoryRequest, SnapshotRequest,
    QuoteSubscription, OptionQuoteLeaseControl,
)
from ati_shared_sdk.common.options.market_reads import OptionMarketRead

from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.market import OptionMarketQuery
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarQuery
from ati_shared_sdk.common.options.underlying_market import UnderlyingHistoryQuery, UnderlyingSubscription, UnderlyingControl, UnderlyingScope
from ati_shared_sdk.common.options.underlying_reference import UnderlyingResearchQuery

router = APIRouter(prefix="/internal/options/v1", tags=["option-market"])


@router.post("/snapshots")
async def snapshots(request: Request):
    return await _read(request, OptionMarketQuery, "snapshot")


@router.post("/calendar")
async def calendar(request: Request):
    return await _read(request, OptionMarketCalendarQuery, "calendar")


async def _query(request, query_type, *, allowed=frozenset({"options", "risk", "orders"})):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Option Market needs explicit service credentials.")
    auth.authenticate(request.headers.get("authorization"), allowed=allowed)
    require(not request.query_params, "MARKET_REQUEST_INVALID", "Option market requests do not accept query overrides.")
    try:
        query = query_type.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("MARKET_REQUEST_INVALID", "A complete scoped option market request is required.") from exc
    service = getattr(request.app.state, "option_market_service", None)
    require(service is not None, "OPTION_MARKET_UNAVAILABLE", "Option Market is unavailable.")
    return service, query


async def _read(request, query_type, method):
    service, query = await _query(request, query_type)
    return await getattr(service, method)(query)


async def _native_read(request, request_type, method):
    service, query = await _query(request, OptionMarketRead)
    parsed = query.parse(request_type)
    return dataclass_to_payload(await service.native_read(parsed, method))


@router.post("/capabilities")
async def capabilities(request: Request):
    return await _native_read(request, OptionScope, "option_capabilities")


@router.post("/contracts/query")
async def contracts(request: Request):
    return await _native_read(request, OptionContractQuery, "list_option_contracts")


@router.post("/contracts/resolve")
async def resolve(request: Request):
    return await _native_read(request, QualificationRequest, "qualify_option_contracts")


@router.post("/quotes/raw-snapshot")
async def raw_snapshot(request: Request):
    return await _native_read(request, SnapshotRequest, "option_snapshot")


@router.post("/history")
async def history(request: Request):
    return await _native_read(request, OptionHistoryRequest, "option_history")


@router.post("/underlying/snapshot")
async def underlying_snapshot(request: Request):
    return await _read(request, UnderlyingScope, "underlying_snapshot")

@router.post("/underlying/paired-research")
async def paired_research_underlying(request: Request):
    return await _read(request, UnderlyingResearchQuery, "paired_research_underlying")


@router.post("/underlying/history")
async def underlying_history(request: Request):
    return await _read(request, UnderlyingHistoryQuery, "underlying_history")


@router.post("/underlying/subscriptions", status_code=201)
async def underlying_subscribe(request: Request):
    service, query = await _query(request, UnderlyingSubscription)
    return await service.underlying_lease(query)


async def _underlying_control(request, subscription_id, operation):
    service, query = await _query(request, UnderlyingControl)
    require(query.subscription_id == subscription_id, "UNDERLYING_STREAM_OWNER_INVALID", "Underlying subscription identity differs.")
    return await service.underlying_lease(query, operation=operation)


@router.post("/underlying/subscriptions/{subscription_id}/heartbeat")
async def underlying_heartbeat(request: Request, subscription_id: str):
    return await _underlying_control(request, subscription_id, "heartbeat")


@router.post("/underlying/subscriptions/{subscription_id}/stop")
async def underlying_stop(request: Request, subscription_id: str):
    return await _underlying_control(request, subscription_id, "stop")


@router.post("/quotes/subscriptions", status_code=201)
async def subscribe(request: Request):
    service, query = await _query(request, OptionMarketRead)
    parsed = query.parse(QuoteSubscription)
    return await service.quote_lease(parsed)


async def _quote_control(request, subscription_id, operation):
    service, query = await _query(request, OptionMarketRead)
    parsed = query.parse(OptionQuoteLeaseControl)
    require(parsed.subscription_id == subscription_id, "OPTION_STREAM_OWNER_INVALID", "Quote lease identity differs.")
    return await service.quote_lease(parsed, operation=operation)


@router.post("/quotes/subscriptions/{subscription_id}/heartbeat")
async def heartbeat(request: Request, subscription_id: str):
    return await _quote_control(request, subscription_id, "heartbeat")


@router.post("/quotes/subscriptions/{subscription_id}/stop")
async def stop(request: Request, subscription_id: str):
    return await _quote_control(request, subscription_id, "stop")


@router.post("/model-inputs")
async def model_inputs(request: Request):
    from ati_shared_sdk.common.options.model_market import OptionModelInputQuery
    service, query = await _query(request, OptionModelInputQuery, allowed=frozenset({"options", "risk"}))
    return await service.model_inputs(query)


@router.post('/chain-model-inputs')
async def chain_model_inputs(request: Request):
    from ati_shared_sdk.common.options.model_market import OptionModelInputQuery
    service, query = await _query(request,OptionModelInputQuery,allowed=frozenset({'options'}))
    return await service.chain_model_inputs(query)



@router.post('/bars/capability')
async def bar_capability(request: Request):
    service, query = await _query(request, OptionMarketRead)
    return dataclass_to_payload(await service.bar_stream_capability(query.parse(OptionScope)))


@router.post('/bars/subscriptions', status_code=201)
async def bar_subscribe(request: Request):
    from algo_trader_broker_sdk.options_bars import OptionBarSubscription
    service, query = await _query(request, OptionMarketRead)
    return await service.bar_lease(query.parse(OptionBarSubscription))


async def _bar_control(request, subscription_id, operation):
    from algo_trader_broker_sdk.options_bars import OptionBarLeaseControl
    service, query = await _query(request, OptionMarketRead)
    parsed = query.parse(OptionBarLeaseControl)
    require(parsed.subscription_id == subscription_id, 'OPTION_STREAM_OWNER_INVALID', 'Bar lease identity differs.')
    return await service.bar_lease(parsed, operation=operation)


@router.post('/bars/subscriptions/{subscription_id}/heartbeat')
async def bar_heartbeat(request: Request, subscription_id: str):
    return await _bar_control(request, subscription_id, 'heartbeat')


@router.post('/bars/subscriptions/{subscription_id}/stop')
async def bar_stop(request: Request, subscription_id: str):
    return await _bar_control(request, subscription_id, 'stop')
