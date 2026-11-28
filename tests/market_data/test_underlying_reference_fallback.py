"""Only research may fall back; current complete observations take priority."""
import asyncio
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.underlying_reference import UnderlyingResearchReference
from tests.broker_runner.test_underlying_reference_store import quote,query
from src.market_data.model_inputs import read_aligned_quotes
from src.market_data.options_service import OptionMarketService


def setup(purpose='RESEARCH'):
    current=query().context
    request=N(context=current,legs=[N(contract=N(underlying='QQQ',contract_id='synthetic'))],purpose=purpose,
        market_query=lambda:object(),max_leg_skew_ms=2000)
    reference=UnderlyingResearchReference.from_observation(query(),quote(),'NATIVE_SNAPSHOT','2026-11-13T22:00:00Z')
    service=N(snapshot=AsyncMock(return_value=N(quotes=[N(contract_id='synthetic',as_of=quote().as_of,bid='1',ask='2')])),
        underlying_snapshot=AsyncMock(return_value=quote(context=current)),
        underlying_research_reference=AsyncMock(return_value=reference))
    return service,request,reference


@pytest.mark.asyncio
async def test_complete_live_quote_has_priority_without_waiting_for_reference_throttle_or_native_history():
    service,request,_=setup()
    _,native=await read_aligned_quotes(service,request)
    assert native.context==request.context
    service.underlying_research_reference.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('missing',[True,False])
async def test_empty_or_partial_read_returns_explicit_old_context_wrapper_not_current_cast(missing):
    service,request,reference=setup()
    service.underlying_snapshot=(AsyncMock(side_effect=OptionDomainError('UNDERLYING_QUOTE_MISSING','empty')) if missing
        else AsyncMock(return_value=quote(context=request.context,ask=None)))
    _,result=await read_aligned_quotes(service,request)
    assert result==reference and result.observation.context!=request.context
    assert result.observation.price_quality=='CURRENT' and result.quote_basis=='LAST_KNOWN_RESEARCH_OBSERVATION'
    assert result.observation.as_of==quote().as_of


@pytest.mark.asyncio
@pytest.mark.parametrize('purpose',['ENTRY','PROTECTION'])
async def test_execution_paths_never_request_retained_reference_even_captured_current(purpose):
    service,request,_=setup(purpose)
    service.underlying_snapshot=AsyncMock(side_effect=OptionDomainError('UNDERLYING_QUOTE_MISSING','empty'))
    with pytest.raises(OptionDomainError,match='UNDERLYING_QUOTE_MISSING'):
        await read_aligned_quotes(service,request)
    service.underlying_research_reference.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('purpose',['ENTRY','PROTECTION'])
async def test_unexpected_wrapper_on_snapshot_transport_is_explicitly_rejected(purpose):
    service,request,reference=setup(purpose)
    service.underlying_snapshot=AsyncMock(return_value=reference)
    with pytest.raises(OptionDomainError,match='UNDERLYING_REFERENCE_RESEARCH_ONLY'):
        await read_aligned_quotes(service,request)


@pytest.mark.asyncio
async def test_paired_research_shares_retained_book_while_ibkr_last_only_read_is_pending():
    _, _, reference = setup()
    service = OptionMarketService(N(guard_option_context=AsyncMock()))
    stopped = asyncio.Event()

    async def last_only(_):
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    service.underlying_snapshot = AsyncMock(side_effect=last_only)
    service.underlying_research_reference = AsyncMock(return_value=reference)
    try:
        async with asyncio.timeout(2):
            values = await asyncio.gather(*(service.paired_research_underlying(query()) for _ in range(4)))
        assert values == [reference] * 4 and stopped.is_set()
        service.underlying_snapshot.assert_awaited_once()
        service.underlying_research_reference.assert_awaited_once()
    finally:
        await service.aclose()
