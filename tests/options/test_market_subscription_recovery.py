import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from algo_trader_broker_sdk.errors import BrokerConnectionError
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.market_views import (_underlying_quote_events, quote_events,
                                              workspace_market_session)
from tests.options.test_market_events_no_polling import fixture, native_quote, Source


class SourceWithErrors(Source):
    async def __anext__(self):
        value = await super().__anext__()
        if isinstance(value, Exception):
            raise value
        return value


def frame(event):
    return json.loads(event.split('data: ', 1)[1])


def spot(price='500'):
    as_of = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
    payload = dict(as_of=as_of, bid=price, ask=price, last=price)
    return SimpleNamespace(as_of=as_of, model_dump=lambda **kwargs: payload)


@pytest.mark.asyncio
async def test_underlying_lease_recovers_without_option_resubscription_and_preserves_snapshot():
    spec, service, market, bindings, signals, quotes, _ = fixture()
    first, second = SourceWithErrors(), SourceWithErrors()
    market.stream_underlying_quotes.side_effect = [first, second]
    initial, recovered = spot(), spot('501')
    first.queue.put_nowait(initial)
    with patch('src.options_service.market_views.native_bindings', AsyncMock(return_value=bindings)), \
         patch('src.options_service.market_views.load_workspace', AsyncMock(return_value={})), \
         patch('src.options_service.market_views.workspace_view', return_value={}), \
         patch('src.options_service.market_views.MARKET_RETRY_BASE_SECONDS', .001):
        source = quote_events(service, spec.basket_id, 'alice', 'plan', spec, market,
                              datetime.now(timezone.utc) + timedelta(minutes=1))
        try:
            observed = frame(await asyncio.wait_for(anext(source), 1))
            assert observed['underlying_quote']['bid'] == '500'
            first.queue.put_nowait(OptionDomainError('UNDERLYING_LEASE_LOST', 'Lease ended.'))
            lost = frame(await asyncio.wait_for(anext(source), 1))
            assert lost['underlying_quote'] is None
            assert lost['underlying_snapshot']['as_of'] == initial.as_of
            assert lost['underlying_error']['retryable'] is True
            assert first.closed
            second.queue.put_nowait(recovered)
            restored = frame(await asyncio.wait_for(anext(source), 1))
            assert restored['underlying_quote']['bid'] == '501'
            assert restored['underlying_error'] is None
            assert restored['underlying_status'] == 'OBSERVED'
            market.stream_quotes.assert_awaited_once()
            assert market.stream_underlying_quotes.await_count == 2
            owners = [call.args[0].owner_id for call in market.stream_underlying_quotes.call_args_list]
            assert owners[0] == owners[1], 'Reopen the same consumer scope after releasing its failed lease'
        finally:
            await source.aclose()
        assert second.closed and quotes.closed


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [StopAsyncIteration(), OptionDomainError('OPTION_STREAM_DISCONNECTED', 'Disconnected.'), BrokerConnectionError('Native connection reset.')])
async def test_startup_transport_failure_reports_then_reopens(failure):
    spec, service, market, *_ = fixture()
    second = SourceWithErrors()
    second.queue.put_nowait(spot())
    market.stream_underlying_quotes.side_effect = [failure, second]
    with patch('src.options_service.market_views.MARKET_RETRY_BASE_SECONDS', .001):
        source = _underlying_quote_events(service, market, spec, 'consumer', follow=True)
        try:
            value, error = await anext(source)
            assert value is None and error['retryable']
            value, error = await asyncio.wait_for(anext(source), 1)
            assert value.model_dump()['bid'] == '500'
            assert error is None
        finally:
            await source.aclose()
    assert second.closed


@pytest.mark.asyncio
@pytest.mark.parametrize('code', ['PERMISSION_DENIED', 'UNDERLYING_STREAM_OWNER_INVALID', 'EXECUTION_TARGET_CHANGED', 'UNDERLYING_STREAM_INVALID'])
async def test_identity_permission_and_protocol_failures_do_not_loop(code):
    spec, service, market, *_ = fixture()
    market.stream_underlying_quotes.side_effect = OptionDomainError(code, 'Review this source.')
    source = _underlying_quote_events(service, market, spec, 'consumer', follow=True)
    value, error = await anext(source)
    assert value is None and error == dict(code=code, message='Review this source.', retryable=False)
    with pytest.raises(StopAsyncIteration):
        await anext(source)
    market.stream_underlying_quotes.assert_awaited_once()


@pytest.mark.asyncio
async def test_option_transport_failure_marks_sse_as_retryable():
    spec, service, market, bindings, signals, _, underlying = fixture()
    quotes = SourceWithErrors()
    quotes.queue.put_nowait(OptionDomainError('OPTION_STREAM_LEASE_LOST', 'Lease ended.'))
    market.stream_quotes.return_value = quotes
    with patch('src.options_service.market_views.native_bindings', AsyncMock(return_value=bindings)), \
         patch('src.options_service.market_views.load_workspace', AsyncMock(return_value={})):
        source = quote_events(service, spec.basket_id, 'alice', 'plan', spec, market,
                              datetime.now(timezone.utc) + timedelta(minutes=1))
        event = await anext(source)
        assert 'event: market_error' in event
        assert frame(event)['retryable'] is True
        await source.aclose()
    assert quotes.closed and underlying.closed


@pytest.mark.asyncio
async def test_slow_optional_calendar_never_blocks_native_quotes_or_repeats_on_push():
    spec, service, market, bindings, signals, quotes, underlying = fixture()
    market.calendar = AsyncMock(side_effect=lambda query: None)
    waiting = asyncio.Event()
    async def calendar(query):
        await waiting.wait()
    market.calendar.side_effect = calendar
    with patch('src.options_service.market_views.native_bindings', AsyncMock(return_value=bindings)), \
         patch('src.options_service.market_views.load_workspace', AsyncMock(return_value={})), \
         patch('src.options_service.market_views.workspace_view', return_value={}):
        source = quote_events(service, spec.basket_id, 'alice', 'plan', spec, market,
                              datetime.now(timezone.utc) + timedelta(minutes=1))
        try:
            for leg in spec.legs:
                quotes.queue.put_nowait(native_quote(leg))
                observed = frame(await asyncio.wait_for(anext(source), 1))
                assert observed['market_session']['is_open'] is None
                assert observed['market_session']['reason'] == 'CALENDAR_WAITING'
            market.calendar.assert_awaited_once()
        finally:
            await source.aclose()


def calendar_evidence(spec):
    return dict(expires_at='2026-10-23T22:00:00Z', calendar=dict(trade_date='2026-10-23',
        observed_at='2026-10-23T12:00:00Z', sources=[dict(valid_from='2026-10-23T00:00:00Z', valid_until='2026-10-24T00:00:00Z')],
        sessions=[dict(canonical_id=leg.contract.contract_id, is_trading_day=True,
            session_open_at='2026-10-23T13:30:00Z', session_close_at='2026-10-23T20:15:00Z', reason_codes=[])
            for leg in spec.legs]))


@pytest.mark.parametrize('at,status,opened', [('2026-10-23T13:29:59Z', 'PREOPEN', False),
    ('2026-10-23T13:30:00Z', 'OPEN', True), ('2026-10-23T20:15:00Z', 'CLOSED', False),
    ('2026-10-23T22:00:00Z', 'CLOSED', False), ('2026-10-24T13:30:00Z', 'UNKNOWN', None)])
def test_market_session_uses_native_boundaries_and_never_retains_expired_open_state(at, status, opened):
    spec, *_ = fixture()
    observed = workspace_market_session(calendar_evidence(spec), spec, datetime.fromisoformat(at))
    assert observed['status'] == status
    assert observed['is_open'] is opened
    assert observed['display_only']


def test_calendar_unknown_holiday_partial_and_scope_are_distinct():
    spec, *_ = fixture()
    now = datetime.fromisoformat('2026-10-23T14:00:00Z')
    assert workspace_market_session(None, spec, now)['is_open'] is None
    evidence = calendar_evidence(spec)
    row = evidence['calendar']['sessions'][0]
    row.update(is_trading_day=False, session_open_at=None, session_close_at=None, reason_codes=['MARKET_CLOSED'])
    observed = workspace_market_session(evidence, spec, now)
    assert observed['status'] == 'PARTIAL_SESSION' and observed['is_open'] is False
    evidence['calendar']['sessions'] = [row]
    assert workspace_market_session(evidence, spec, now)['reason'] == 'CALENDAR_SCOPE_CHANGED'


def test_expired_open_session_is_unknown_but_retains_proven_close_for_display():
    spec, *_ = fixture()
    evidence = calendar_evidence(spec)
    evidence['expires_at'] = '2026-10-23T14:01:00Z'
    opened = workspace_market_session(evidence, spec, datetime.fromisoformat('2026-10-23T14:02:00Z'))
    assert opened['is_open'] is None and opened['reason'] == 'CALENDAR_EXPIRED'
    closed = workspace_market_session(evidence, spec, datetime.fromisoformat('2026-10-23T20:15:00Z'))
    assert closed['is_open'] is False and closed['evidence_current'] is False
    assert closed['display_only'] is True
