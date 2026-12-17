import json
from datetime import datetime, date, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.history_requirements import HistoryRequirement
from ati_shared_sdk.common.market_data.api import MarketDataRangeResponse, MarketDataServiceResponseError
from src.strategy_spec_service.combination_history import CachedReportHistoryProvider
from src.strategy_spec_service.combination_refresh import ReportInputsUnavailable
from src.strategy_spec_service.combination_calendar import CashSession

UTC = timezone.utc
DAY = date(2026, 10, 16)
OPEN = datetime(2026, 10, 16, 13, 30, tzinfo=UTC)
CLOSE = OPEN + timedelta(hours=6, minutes=30)
SELECTED = OPEN + timedelta(minutes=20)
SESSION = CashSession(DAY, OPEN, CLOSE, 'test', 'hash')


def bars():
    result = []
    stamp = OPEN
    while stamp < CLOSE:
        result.append({'timestamp': stamp + timedelta(minutes=5), 'start': stamp,
                       'end': stamp+timedelta(minutes=5), 'is_closed': None,
                       'open': 100., 'high': 102., 'low': 98., 'close': 101., 'volume': 1000.})
        stamp += timedelta(minutes=5)
    return result


def setup(rows=None):
    rows = bars() if rows is None else rows
    client = SimpleNamespace(fetch_historical=AsyncMock(return_value=MarketDataRangeResponse(
        symbol='ABC', timeframe='bar_5m', count=len(rows), items=rows)))
    async def day(value):
        return SESSION if value == DAY else CashSession(value, None, None, 'test', value.isoformat())
    provider = CachedReportHistoryProvider(client, calendar=SimpleNamespace(session=day),
                                           clock=lambda: CLOSE+timedelta(minutes=5))
    return provider, client


async def prepare(provider, requirement=None):
    return await provider.prepare(symbol='ABC', timeframe='5m', selected_at=SELECTED,
                                  session=SESSION.payload(), requirement=requirement or HistoryRequirement.bars(3))


@pytest.mark.asyncio
async def test_end_labelled_rows_normalize_once_and_missing_cache_can_schedule_backfill():
    provider, client = setup()
    history = await prepare(provider)
    assert history.bars[0]['timestamp'] == SELECTED.isoformat()
    assert history.bars[-1]['end'] == CLOSE.isoformat()
    assert len(history.warmup_bars) == 4 and len(history.bars) == 74
    assert history.manifest['closureEvidence'] == ['elapsed-explicit-interval']
    assert history.manifest['normalizationVersion'] == 'explicit-interval-start.v1'
    assert client.fetch_historical.call_args.kwargs['schedule_backfill'] is True
    again = await prepare(provider)
    assert again.manifest == history.manifest
    assert history.manifest['rawContentHash'] != history.manifest['normalizedContentHash']


@pytest.mark.asyncio
@pytest.mark.parametrize('missing_bar', [False, True])
async def test_verified_provider_outage_uses_only_complete_cached_bars(missing_bar):
    rows = bars()
    if missing_bar:
        rows.pop(20)
    provider, client = setup(rows)
    client.fetch_verified_historical = AsyncMock(
        side_effect=MarketDataServiceResponseError(503, 'Historical provider range incomplete'))
    if missing_bar:
        with pytest.raises(ReportInputsUnavailable, match='REPORT_HISTORY_UNAVAILABLE') as failure:
            await prepare(provider)
        assert str(failure.value.__cause__) == 'REPORT_SCORED_BARS_INCOMPLETE'
    else:
        history = await prepare(provider)
        assert len(history.bars) == 74
        assert history.manifest['source'] == 'market-data/shared-cache'
        assert history.manifest['request']['verifiedProviderRange'] is False
        assert history.manifest['request']['scheduleBackfill'] is False
    assert client.fetch_historical.await_args.kwargs == {
        **client.fetch_verified_historical.await_args.kwargs, 'schedule_backfill': False}


@pytest.mark.asyncio
async def test_verified_provider_access_refusal_does_not_switch_source():
    provider, client = setup()
    client.fetch_verified_historical = AsyncMock(side_effect=MarketDataServiceResponseError(403, 'Forbidden'))
    with pytest.raises(ReportInputsUnavailable, match='REPORT_HISTORY_UNAVAILABLE'):
        await prepare(provider)
    client.fetch_historical.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('changed', [False, True])
async def test_corporate_action_query_keeps_replay_identity_and_requires_published_content(changed):
    provider, client = setup()
    prior = await prepare(provider)
    source_rows = bars()
    if changed:
        source_rows[20]['volume'] += 1
    client.fetch_historical.return_value = MarketDataRangeResponse(symbol='ABC', timeframe='5m', count=0, items=[])

    async def verified(symbol, timeframe, start, end):
        if symbol == 'ABC':
            raise MarketDataServiceResponseError(503, 'Historical provider range incomplete')
        return MarketDataRangeResponse(symbol=symbol, timeframe=timeframe, count=len(source_rows), items=source_rows,
            sourceCoverage={'complete': True, 'basis': 'ib-successful-all-chunks.v1', 'symbol': symbol,
                            'timeframe': timeframe, 'start': start.isoformat(), 'end': end.isoformat()})

    client.fetch_verified_historical = AsyncMock(side_effect=verified)
    alias = {'querySymbol': 'XYZ', 'normalizedContentHash': prior.manifest['normalizedContentHash'],
             'publishedJobId': 'published-old-run'}
    kwargs = dict(symbol='ABC', timeframe='5m', selected_at=SELECTED, session=SESSION.payload(),
                  requirement=HistoryRequirement.bars(3), history_alias=alias)
    if changed:
        with pytest.raises(ReportInputsUnavailable, match='REPORT_HISTORY_UNAVAILABLE') as failure:
            await provider.prepare(**kwargs)
        assert str(failure.value.__cause__) == 'REPORT_HISTORY_ALIAS_CONTENT_MISMATCH'
    else:
        history = await provider.prepare(**kwargs)
        assert history.bars == prior.bars and history.warmup_bars == prior.warmup_bars
        assert history.manifest['sourceIdentity']['symbol'] == 'XYZ'
        assert history.manifest['historyAlias'] == {'replaySymbol': 'ABC', **alias}


@pytest.mark.parametrize('mutation,code', [
    (lambda rows: rows.pop(20), 'SCORED_BARS_INCOMPLETE'),
    (lambda rows: rows.pop(2), 'WARMUP_BARS_INCOMPLETE'),
    (lambda rows: rows.insert(5, {**rows[5], 'close': 100.5}), 'BOUNDARY_INVALID'),
    (lambda rows: rows[5].update(is_closed=False), 'NOT_CLOSED'),
    (lambda rows: rows[5].update(start=None), 'BOUNDARY_MISSING'),
    (lambda rows: rows[5].update(volume=None), 'VALUES_INVALID'),
    (lambda rows: rows[5].update(high=90), 'VALUES_INVALID'),
])
@pytest.mark.asyncio
async def test_missing_invalid_or_unclosed_bars_fail_closed(mutation, code):
    rows = bars()
    mutation(rows)
    provider, _ = setup(rows)
    with pytest.raises(ReportInputsUnavailable, match=code):
        await prepare(provider)


@pytest.mark.asyncio
async def test_warmup_is_not_in_score_and_corrections_change_content_version():
    provider, client = setup()
    initial = await prepare(provider)
    rows = bars()
    rows[0]['volume'] = 2000.
    client.fetch_historical.return_value = MarketDataRangeResponse(symbol='ABC', timeframe='5m', count=len(rows), items=rows)
    corrected = await prepare(provider)
    assert initial.bars == corrected.bars
    assert initial.manifest['rawContentHash'] != corrected.manifest['rawContentHash']
    assert initial.manifest['normalizedContentHash'] != corrected.manifest['normalizedContentHash']


@pytest.mark.asyncio
async def test_inclusive_endpoint_does_not_admit_live_post_close_bucket_or_change_input_hash():
    provider, client = setup()
    first = await prepare(provider)
    rows = bars()
    rows.append({**rows[-1], 'timestamp': CLOSE, 'start': CLOSE,
                                'end': CLOSE+timedelta(minutes=5), 'is_closed': False})
    client.fetch_historical.return_value = MarketDataRangeResponse(symbol='ABC', timeframe='5m', count=len(rows), items=rows)
    assert (await prepare(provider)).manifest == first.manifest


@pytest.mark.asyncio
async def test_future_and_unaligned_sessions_do_not_start_read():
    provider, client = setup()
    provider.clock = lambda: CLOSE
    with pytest.raises(ReportInputsUnavailable, match='SESSION_NOT_FINAL'):
        await prepare(provider)
    client.fetch_historical.assert_not_called()
    with pytest.raises(ReportInputsUnavailable, match='ALIGNMENT_UNSUPPORTED'):
        await provider.prepare(symbol='ABC', timeframe='15m', selected_at=SELECTED,
                               session=SESSION.payload(), requirement=HistoryRequirement())

@pytest.mark.parametrize("days", [3, 400])
@pytest.mark.asyncio
async def test_stateful_fixed_source_start_does_not_slide_with_report_day(days):
    first_rows = bars()
    second_rows = [{**row, **{key: row[key] + timedelta(days=days) for key in ('timestamp','start','end')}} for row in first_rows]
    second_open, second_close = OPEN + timedelta(days=days), CLOSE + timedelta(days=days)
    second = CashSession(DAY + timedelta(days=days), second_open, second_close, 'test', 'next')
    client = SimpleNamespace(fetch_historical=AsyncMock(return_value=MarketDataRangeResponse(
        symbol='ABC', timeframe='5m', count=len(first_rows+second_rows), items=first_rows+second_rows)))
    async def calendar(day):
        return SESSION if day == DAY else second if day == second.session_date else CashSession(day,None,None,'test',str(day))
    provider = CachedReportHistoryProvider(client,calendar=SimpleNamespace(session=calendar),clock=lambda:second_close+timedelta(minutes=5))
    common = {'symbol':'ABC','timeframe':'5m','requirement':HistoryRequirement.bars(3),'history_anchor':OPEN,'require_contiguous_context':True}
    initial = await provider.prepare(**common,selected_at=SELECTED,session=SESSION.payload())
    later = await provider.prepare(**common,selected_at=second_open+timedelta(minutes=20),session=second.payload())
    assert initial.manifest['stateSourceStart'] == later.manifest['stateSourceStart']
    assert later.warmup_bars[:len(first_rows)] == initial.warmup_bars + initial.bars
    assert len(later.warmup_bars) == 82
    # Losing an old state-bearing bar must not pass merely because the latest
    # finite warmup is present.
    incomplete = first_rows[:10] + first_rows[11:] + second_rows
    client.fetch_historical.return_value = MarketDataRangeResponse(symbol='ABC',timeframe='5m',count=len(incomplete),items=incomplete)
    with pytest.raises(ReportInputsUnavailable,match='WARMUP_BARS_INCOMPLETE'):
        await provider.prepare(**common,selected_at=second_open+timedelta(minutes=20),session=second.payload())


@pytest.mark.asyncio
async def test_state_machine_requires_fixed_anchor_instead_of_rolling_warmup():
    provider, _ = setup()
    with pytest.raises(ReportInputsUnavailable,match='STATE_SOURCE_ANCHOR_REQUIRED'):
        await provider.prepare(symbol='ABC',timeframe='5m',selected_at=SELECTED,session=SESSION.payload(),
            requirement=HistoryRequirement.bars(3),require_contiguous_context=True)


@pytest.mark.asyncio
async def test_identical_cache_intervals_with_start_and_end_labels_count_once():
    rows=bars()
    rows.insert(5,{**rows[5], 'timestamp':rows[5]['start']})
    provider,_=setup(rows)
    result=await prepare(provider)
    assert len(result.bars)==74 and len(result.warmup_bars)==4

@pytest.mark.asyncio
async def test_only_verified_full_provider_range_can_use_sparse_no_trade_intervals():
    rows=bars();rows.pop(20);rows.pop(0)
    provider,client=setup(rows)
    proof=dict(complete=True,basis='ib-successful-all-chunks.v1',symbol='ABC',timeframe='bar_5m',start=(OPEN-timedelta(days=14)).isoformat(),end=CLOSE.isoformat())
    client.fetch_historical.return_value=MarketDataRangeResponse(symbol='ABC',timeframe='bar_5m',count=len(rows),items=rows,sourceCoverage=proof)
    history=await prepare(provider,HistoryRequirement.bars(2))
    assert len(history.bars)==73 and history.manifest['missingScoredSlots']==1
    assert history.manifest['sourceCoverage']==proof
    # An incomplete provider range must not make gaps look like zero-volume time.
    proof['complete']=False
    client.fetch_historical.return_value=MarketDataRangeResponse(symbol='ABC',timeframe='bar_5m',count=len(rows),items=rows,sourceCoverage=proof)
    with pytest.raises(ReportInputsUnavailable,match='SCORED_BARS_INCOMPLETE'):
        await prepare(provider,HistoryRequirement.bars(2))
