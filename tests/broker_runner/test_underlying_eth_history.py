"""Both account adapters receive extended-hours history only inside Runner."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock
import json
from pathlib import Path
import pytest
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.underlying_market import UnderlyingHistoryQuery
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.broker_runner import option_underlying_routes as routes


@pytest.mark.asyncio
@pytest.mark.parametrize('broker', ['ALPACA', 'IBKR'])
@pytest.mark.parametrize('timeframe,bar_size', [
    ('1Min', '1 min'), ('5Min', '5 mins'), ('15Min', '15 mins'), ('30Min', '30 mins'),
])
async def test_runner_routes_eth_to_guarded_current_adapter(monkeypatch, broker, timeframe, bar_size):
    spec = OptionExecutionSpec.model_validate(json.loads((Path(__file__).parents[1]/'orders/fixtures/options-journal.json').read_text())['spec'])
    target = spec.execution_target.model_copy(update={'broker':broker})
    query = UnderlyingHistoryQuery(context=target, underlying='SPY', time_from='2026-10-23T08:00:00Z', time_to='2026-10-23T13:30:00Z', timeframe=timeframe)
    at = datetime(2026,10,23,8,30,tzinfo=timezone.utc)
    adapter = N(get_historical_data=AsyncMock(return_value=[N(time=at,open=600,high=602,low=599,close=601,volume=100)]))
    runtime = N(guard=AsyncMock(return_value=(adapter,None)),_nonce='generation')
    monkeypatch.setattr(routes,'_authorize',lambda *_:runtime)
    monkeypatch.setattr(routes,'parse',AsyncMock(return_value=query))
    result = await routes.history(N())
    args = adapter.get_historical_data.call_args
    assert args.kwargs['bar_size'] == bar_size
    assert args.kwargs['what_to_show'] == 'TRADES'
    assert args.kwargs['use_rth'] is False
    assert args.args[0]['symbol'] == 'SPY'
    assert result['bars'][0]['time'] == '2026-10-23T08:30:00Z'
    assert result['source'] == broker+':native_stock_market'
    assert runtime.guard.await_count == 2


@pytest.mark.asyncio
async def test_chain_reference_history_uses_only_bounded_old_sip_bars(monkeypatch):
    spec=OptionExecutionSpec.model_validate(json.loads((Path(__file__).parents[1]/'orders/fixtures/options-journal.json').read_text())['spec'])
    target=spec.execution_target.model_copy(update={'broker':'ALPACA'})
    now=datetime.now(timezone.utc).replace(second=0,microsecond=0)
    end=now-timedelta(days=1)
    def query(at):return UnderlyingHistoryQuery(context=target,underlying='SPY',time_from=utc_string(at-timedelta(minutes=3)),time_to=utc_string(at))
    observed=utc_string(now)
    collector=N(client_factory=MagicMock(),_cached=AsyncMock(return_value={'received_at':observed,'payload':[{
        'symbol':'SPY','bars':[{'t':utc_string(end-timedelta(minutes=1)),'o':600,'h':602,'l':599,'c':601,'v':100},
            {'t':utc_string(end),'o':603,'h':604,'l':602,'c':603,'v':10}]}]}))
    adapter=N(manifest=lambda:N(provider_id='ALPACA'))
    runtime=N(guard=AsyncMock(return_value=(adapter,None)),_nonce='generation')
    request=N(app=N(state=N(option_reference_collector=N(for_adapter=lambda current:collector if current is adapter else None))))
    monkeypatch.setattr(routes,'_authorize',lambda *_:runtime)
    monkeypatch.setattr(routes,'parse',AsyncMock(side_effect=[query(end),query(now)]))
    result=await routes.chain_reference_history(request)
    assert [b['close'] for b in result['bars']]==['601']
    assert collector._cached.await_args.args[4]['feed']=='sip' and runtime.guard.await_count==2
    with pytest.raises(OptionDomainError,match='UNDERLYING_WINDOW_INVALID'):
        await routes.chain_reference_history(request)
    assert collector._cached.await_count==1


@pytest.mark.asyncio
@pytest.mark.parametrize('timeframe,days,bar_size', [('1Hour',30,'1 hour'),('1Day',365,'1 day')])
async def test_longer_chart_frames_keep_native_bars_and_eth_policy(monkeypatch,timeframe,days,bar_size):
    spec=OptionExecutionSpec.model_validate(json.loads((Path(__file__).parents[1]/'orders/fixtures/options-journal.json').read_text())['spec'])
    end=datetime(2026,10,23,13,30,tzinfo=timezone.utc);start=end-timedelta(days=days)
    query=UnderlyingHistoryQuery(context=spec.execution_target,underlying='SPY',time_from=utc_string(start),time_to=utc_string(end),timeframe=timeframe)
    adapter=N(get_historical_data=AsyncMock(return_value=[N(time=start,open=600,high=602,low=599,close=601,volume=100)]))
    runtime=N(guard=AsyncMock(return_value=(adapter,None)),_nonce='generation')
    monkeypatch.setattr(routes,'_authorize',lambda *_:runtime);monkeypatch.setattr(routes,'parse',AsyncMock(return_value=query))
    result=await routes.history(N())
    assert result['bars'][0]['time']==utc_string(start)
    assert adapter.get_historical_data.call_args.kwargs['bar_size']==bar_size
    assert adapter.get_historical_data.call_args.kwargs['duration']==str(days)+' D'
    assert adapter.get_historical_data.call_args.kwargs['use_rth'] is False
