import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from algo_trader_broker_sdk.options import BrokerOptionBinding
from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.models import ExecutionTarget, Quote
from src.options_service.market_views import quote_events
from src.options_service.events import LocalEvents
from tests.orders.test_options_groups_mariadb import inputs


class Source:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.reads, self.closed = 0, False
    def __aiter__(self):
        return self
    async def __anext__(self):
        self.reads += 1
        return await self.queue.get()
    async def aclose(self):
        self.closed = True


class Signals(Source):
    async def open(self):
        return self
    async def wait(self):
        return await anext(self)


def fixture():
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='account', profile_id='profile', expected_generation=1)
    spec, _ = inputs(target)
    spec = spec.model_copy(update={'entry_policy': spec.entry_policy.model_copy(update={'max_quote_age_ms': 1000})})
    signals, quotes, underlying = Signals(), Source(), Source()
    bindings = tuple(BrokerOptionBinding(adapter_id='fixture', adapter_version='1', environment='paper',
        account_scope=target.account_id, canonical_id=leg.contract.contract_id, broker_contract_id=str(i),
        local_symbol=str(i), exchange=None, qualified_at=utc_string(datetime.now(timezone.utc)), metadata_version='1')
        for i, leg in enumerate(spec.legs))
    market = SimpleNamespace(capabilities=AsyncMock(return_value={'feeds': ['OPRA'], 'default_feed': 'OPRA'}),
        stream_quotes=AsyncMock(return_value=quotes), stream_underlying_quotes=AsyncMock(return_value=underlying))
    service = SimpleNamespace(repository=SimpleNamespace(events=SimpleNamespace(signals=signals)),
        market_pubsub=object(), proposals=SimpleNamespace(feed=None), guard=SimpleNamespace(guard=AsyncMock()))
    return spec, service, market, bindings, signals, quotes, underlying


async def until(predicate):
    async with asyncio.timeout(1):
        while not predicate():
            await asyncio.sleep(0)


def native_quote(leg):
    now = utc_string(datetime.now(timezone.utc))
    fields = {name: None for name in Quote.model_fields if name not in {'contract_id', 'as_of'}}
    fields.update(bid='2', ask='3', bid_size=10, ask_size=10, received_at=now,
                  provider='ALPACA', feed='OPRA', quality='EXECUTABLE')
    return SimpleNamespace(canonical_id=leg.contract.contract_id, quote_at=now, **fields)


@pytest.mark.asyncio
@pytest.mark.parametrize('resync', [False, True])
async def test_idle_and_unrelated_workspace_events_never_read_workspace_or_guard(resync):
    spec, service, market, bindings, signals, quotes, underlying = fixture()
    load = AsyncMock(return_value={})
    with patch('src.options_service.market_views.native_bindings', AsyncMock(return_value=bindings)), \
         patch('src.options_service.market_views.load_workspace', load), \
         patch('src.options_service.market_views.workspace_view', return_value={}):
        source = quote_events(service, spec.basket_id, 'alice', 'plan', spec, market,
                              datetime.now(timezone.utc)+timedelta(minutes=1))
        waiting = asyncio.create_task(anext(source))
        try:
            await until(lambda: signals.reads == 1)
            for _ in range(30):
                await asyncio.sleep(0)
            assert load.await_count == 1 and not waiting.done()
            service.guard.guard.assert_not_awaited()
            signals.queue.put_nowait([('options.workspace', digest(['alice', 'another-basket']))])
            await until(lambda: signals.reads == 2)
            assert load.await_count == 1 and not waiting.done()
            signals.queue.put_nowait([('runtime.resync', '*') if resync else
                                     ('options.workspace', digest(['alice', spec.basket_id]))])
            assert 'event: market_quote' in await asyncio.wait_for(waiting, 1)
            assert load.await_count == 2
            service.guard.guard.assert_awaited_once()
        finally:
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            await source.aclose()
        assert quotes.closed and underlying.closed


@pytest.mark.asyncio
async def test_quote_expiry_emits_once_without_network_reads_or_timestamp_renewal():
    spec, service, market, bindings, signals, quotes, underlying = fixture()
    load = AsyncMock(return_value={})
    with patch('src.options_service.market_views.native_bindings', AsyncMock(return_value=bindings)), \
         patch('src.options_service.market_views.load_workspace', load), \
         patch('src.options_service.market_views.workspace_view', return_value={}):
        source = quote_events(service, spec.basket_id, 'alice', 'plan', spec, market,
                              datetime.now(timezone.utc)+timedelta(minutes=1))
        originals = [native_quote(leg) for leg in spec.legs]
        for quote in originals:
            quotes.queue.put_nowait(quote)
            await asyncio.wait_for(anext(source), 1)
        assert service.guard.guard.await_count == 2 and load.await_count == 1
        expired = await asyncio.wait_for(anext(source), 2)
        assert all(quote.quote_at in expired for quote in originals)
        assert service.guard.guard.await_count == 2 and load.await_count == 1
        # Both quotes share the same millisecond in most runs; if their actual
        # expirations differ, the second has its own single display transition.
        waiting = asyncio.create_task(anext(source))
        try:
            for _ in range(30):
                await asyncio.sleep(0)
            if waiting.done():
                waiting.result()
                waiting = asyncio.create_task(anext(source))
                for _ in range(30):
                    await asyncio.sleep(0)
            assert not waiting.done()
            assert signals.reads == 1 and quotes.reads == len(originals)+1
            assert service.guard.guard.await_count == 2 and load.await_count == 1
        finally:
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            await source.aclose()


@pytest.mark.asyncio
async def test_silent_quote_stream_closes_at_authorization_deadline_without_refresh_reads():
    spec, service, market, bindings, signals, quotes, underlying = fixture()
    load = AsyncMock(return_value={})
    with patch('src.options_service.market_views.native_bindings', AsyncMock(return_value=bindings)), \
         patch('src.options_service.market_views.load_workspace', load):
        source = quote_events(service, spec.basket_id, 'alice', 'plan', spec, market,
                              datetime.now(timezone.utc)+timedelta(milliseconds=50))
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(source), 1)
        # If startup exhausts this very short authorization window, no source
        # read may start at all. Otherwise each source has one blocking read.
        assert load.await_count == 1 and max(signals.reads, quotes.reads, underlying.reads) <= 1
        service.guard.guard.assert_not_awaited()
        assert quotes.closed and underlying.closed


@pytest.mark.asyncio
async def test_basket_change_notification_is_scoped_to_owner_and_waits_for_commit():
    callbacks, notifications = [], Mock()
    events = LocalEvents(None)
    events.signals = SimpleNamespace(notify=notifications)
    events.append = AsyncMock(return_value={'event_id': 'event'})
    session = SimpleNamespace(after_commit=callbacks.append)
    with patch('src.options_service.events.row', AsyncMock(return_value={
        'subject': 'alice', 'resource_version': 1, 'context': '{}', 'context_hash': digest({})})):
        await events.basket(session, 'basket', 'command.start', 'command', {})
    notifications.assert_not_called()
    for callback in callbacks:
        callback()
    notifications.assert_called_once_with('options.workspace', digest(['alice', 'basket']))
    assert digest(['alice', 'basket']) != digest(['bob', 'basket'])
