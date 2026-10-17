import json
from datetime import datetime, date, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.history_requirements import HistoryRequirement
from ati_shared_sdk.common.market_data.api import MarketDataRangeResponse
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
async def test_end_labelled_rows_normalize_once_and_cached_read_never_schedules_backfill():
    provider, client = setup()
    history = await prepare(provider)
    assert history.bars[0]['timestamp'] == SELECTED.isoformat()
    assert history.bars[-1]['end'] == CLOSE.isoformat()
    assert len(history.warmup_bars) == 4 and len(history.bars) == 74
    assert history.manifest['closureEvidence'] == ['elapsed-explicit-interval']
    assert history.manifest['normalizationVersion'] == 'explicit-interval-start.v1'
    assert client.fetch_historical.call_args.kwargs['schedule_backfill'] is False
    again = await prepare(provider)
    assert again.manifest == history.manifest
    assert history.manifest['rawContentHash'] != history.manifest['normalizedContentHash']


@pytest.mark.parametrize('mutation,code', [
    (lambda rows: rows.pop(20), 'SCORED_BARS_INCOMPLETE'),
    (lambda rows: rows.pop(2), 'WARMUP_BARS_INCOMPLETE'),
    (lambda rows: rows.insert(5, rows[5]), 'BOUNDARY_INVALID'),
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
