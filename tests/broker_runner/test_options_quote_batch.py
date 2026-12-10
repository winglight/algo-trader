import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from algo_trader_broker_sdk.options import OptionQuote, OptionScope
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.broker_runner import options_stream_routes


@pytest.mark.asyncio
@pytest.mark.parametrize(('owner', 'guard_calls'), [('workbench-chain-page', 1), ('ordinary', 2)])
async def test_only_workbench_research_coalesces_quote_guards(monkeypatch, owner, guard_calls):
    scope = OptionScope(protocol_version='options/1.0', execution_target='a' * 64, profile_id='paper',
                        account='test', environment='paper', expected_generation=1)
    cid = 'opt_' + 'b' * 64
    binding = NS(canonical_id=cid, adapter_id='ibkr-paper')
    parsed = NS(owner_id=owner, lease_seconds=30, feed='IBKR_LIVE', purpose='RESEARCH', bindings=(binding,))
    observed = '2026-12-10T13:10:00Z'
    closed = asyncio.Event()

    async def native_quotes(request):
        try:
            for bid in ('1', '1.01', '1.02'):
                yield OptionQuote(cid, bid, '1.1', 1, 1, observed, observed, 'IBKR', request.feed,
                    'EXECUTABLE', scope.account, None, None, None, None, None, None, None, None, None)
            await asyncio.Future()
        finally:
            closed.set()

    adapter = NS(adapter_id=binding.adapter_id, bind_option_account=Mock(), stream_option_quotes=native_quotes)
    runtime = NS(_nonce='before', current_account=AsyncMock(return_value=(adapter, 'verified')),
                 guard=AsyncMock(return_value=(adapter, 'verified')))
    captured = {}

    async def start_stream(kind, iterator, **kwargs):
        captured['iterator'] = iterator
        return NS(stream_id='subscription', channel='feed', owner_id=owner)

    manager = NS(publisher_available=True, start_stream=start_stream)
    request = NS(app=NS(state=NS(stream_manager=manager)))
    monkeypatch.setattr(options_stream_routes, '_authorize', lambda *_: runtime)
    monkeypatch.setattr(options_stream_routes, '_parse', AsyncMock(return_value=parsed))
    monkeypatch.setattr(options_stream_routes, 'scope_of', lambda _: scope)
    await options_stream_routes.subscribe(request)
    stream = captured['iterator']
    try:
        assert (await anext(stream)).quote.bid == '1'
        assert (await anext(stream)).quote.bid == '1.01'
        assert runtime.guard.await_count == guard_calls
        runtime._nonce = 'after'
        with pytest.raises(OptionDomainError) as error:
            await anext(stream)
        assert error.value.code == 'EXECUTION_TARGET_CHANGED'
    finally:
        await stream.aclose()
    assert closed.is_set()
