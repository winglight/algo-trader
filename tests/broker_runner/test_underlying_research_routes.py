"""Real route functions with synthetic native callbacks; no broker requests."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest
from algo_trader_broker_sdk import HistoricalTickBidAsk

from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.underlying_market import UnderlyingScope
from ati_shared_sdk.common.options.underlying_reference import UnderlyingResearchReference
from src.broker_runner import option_underlying_routes as routes
from src.broker_runner.underlying_reference_store import UnderlyingReferenceStore
from tests.broker_runner.test_underlying_reference_store import SourceDatabase,quote,query


@pytest.mark.asyncio
async def test_native_history_reads_actual_bid_ask_with_original_time_and_new_generation_uses_durable_source(monkeypatch):
    db=SourceDatabase();store=UnderlyingReferenceStore(db.session)
    at=datetime.now(timezone.utc)-timedelta(hours=2)
    adapter=N(get_historical_ticks=AsyncMock(return_value=[
        HistoricalTickBidAsk(at,600,600.1,1,2),
        HistoricalTickBidAsk(datetime.now(timezone.utc)+timedelta(days=1),700,701,1,2),
        HistoricalTickBidAsk(at,0,600.1,1,2),
        HistoricalTickBidAsk(at,float('nan'),600.1,1,2),
        N(time=at,bid_price=800,ask_price=801,bid_size=1,ask_size=2)]))
    runtime=N(guard=AsyncMock(return_value=(adapter,None)),_nonce='same')
    request=N(app=N(state=N(underlying_reference_store=store)))
    monkeypatch.setattr(routes,'_authorize',lambda *_:runtime)
    monkeypatch.setattr(routes,'parse',AsyncMock(side_effect=[query(1),query(2)]))
    first=UnderlyingResearchReference.model_validate(await routes.research_reference(request))
    assert first.source_kind=='HISTORICAL_BID_ASK' and first.observation.bid=='600'
    assert first.observation.as_of==at.isoformat().replace('+00:00','Z')
    assert first.observation.quote_time_basis=='PROVIDER_QUOTE' and first.observation.feed=='IBKR_HISTORICAL_BID_ASK'
    kwargs=adapter.get_historical_ticks.await_args.kwargs
    assert kwargs['what_to_show']=='BID_ASK' and kwargs['use_rth'] is False and kwargs['number_of_ticks']==1000
    assert adapter.get_historical_ticks.await_args.args[0]==dict(symbol='QQQ',secType='STK',currency='USD',exchange='SMART')
    request.app.state.underlying_reference_store=UnderlyingReferenceStore(db.session)
    adapter.get_historical_ticks.side_effect=AssertionError('No new history is allowed when durable source exists')
    second=UnderlyingResearchReference.model_validate(await routes.research_reference(request))
    assert second.observation==first.observation and second.observation_hash==first.observation_hash
    assert second.query.context.expected_generation==2 and second.observation.context.expected_generation==1
    assert adapter.get_historical_ticks.await_count==1


@pytest.mark.asyncio
async def test_normal_snapshot_passively_retains_complete_source_and_empty_or_partial_does_not_erase(monkeypatch):
    db=SourceDatabase();store=UnderlyingReferenceStore(db.session)
    original=quote();at=datetime.fromisoformat(original.as_of.replace('Z','+00:00'))
    payload=dict(symbol='QQQ',bid=600,ask=600.1,last=600,bidSize=1,askSize=2,timestamp=at,
        dataFeed='IBKR_LIVE',dataQuality='CURRENT')
    adapter=N(request_market_snapshot=AsyncMock(side_effect=[payload,
        {**payload,'timestamp':None,'bid':None,'ask':None}, {**payload,'ask':None}]))
    runtime=N(guard=AsyncMock(return_value=(adapter,None)),_nonce='same')
    request=N(app=N(state=N(underlying_reference_store=store)))
    monkeypatch.setattr(routes,'_authorize',lambda *_:runtime)
    monkeypatch.setattr(routes,'parse',AsyncMock(return_value=UnderlyingScope(context=query(1).context,underlying='QQQ')))
    first=await routes.snapshot(request)
    with pytest.raises(OptionDomainError,match='UNDERLYING_QUOTE_MISSING'):await routes.snapshot(request)
    partial=await routes.snapshot(request)
    assert partial['ask'] is None
    retained=await store.latest(query())
    assert retained.observation.model_dump(mode='json')==first
    assert retained.observation.context.expected_generation==1 and retained.query.context.expected_generation==2
    assert len(db.rows)==1
