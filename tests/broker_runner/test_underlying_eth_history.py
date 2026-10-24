"""Both account adapters receive extended-hours history only inside Runner."""
from datetime import datetime, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import json
from pathlib import Path
import pytest
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.underlying_market import UnderlyingHistoryQuery
from src.broker_runner import option_underlying_routes as routes


@pytest.mark.asyncio
@pytest.mark.parametrize('broker', ['ALPACA', 'IBKR'])
async def test_runner_routes_eth_to_guarded_current_adapter(monkeypatch, broker):
    spec = OptionExecutionSpec.model_validate(json.loads((Path(__file__).parents[1]/'orders/fixtures/options-journal.json').read_text())['spec'])
    target = spec.execution_target.model_copy(update={'broker':broker})
    query = UnderlyingHistoryQuery(context=target, underlying='SPY', time_from='2026-10-23T08:00:00Z', time_to='2026-10-23T13:30:00Z', timeframe='1Min')
    at = datetime(2026,10,23,8,1,tzinfo=timezone.utc)
    adapter = N(get_historical_data=AsyncMock(return_value=[N(time=at,open=600,high=602,low=599,close=601,volume=100)]))
    runtime = N(guard=AsyncMock(return_value=(adapter,None)),_nonce='generation')
    monkeypatch.setattr(routes,'_authorize',lambda *_:runtime)
    monkeypatch.setattr(routes,'parse',AsyncMock(return_value=query))
    result = await routes.history(N())
    args = adapter.get_historical_data.call_args
    assert args.kwargs['use_rth'] is False
    assert args.args[0]['symbol'] == 'SPY'
    assert result['bars'][0]['time'] == '2026-10-23T08:01:00Z'
    assert result['source'] == broker+':native_stock_market'
    assert runtime.guard.await_count == 2
