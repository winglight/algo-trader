from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from risk_service.session_calendar import BrokerSessionCalendar, BrokerSessionCalendarError


def windows(symbol='MNQ'):
    return [dict(symbol=symbol,date='2026-11-27',session='RTH',sessionProfile='NATIVE_RTH',
        startTime='2026-11-27T14:30:00+00:00',sessionOpen='2026-11-27T14:30:00+00:00',sessionClose='2026-11-27T18:00:00+00:00')]


def source(**kwargs):
    row = dict(symbol='MNQ',session='RTH',contractIdentity={'opaqueContractKey':'native-id'})
    row.update(kwargs)
    return {'metadata':{'sessionCalendarSources':[row]}}


@pytest.mark.asyncio
async def test_consumer_passes_opaque_identity_and_reads_once_until_native_calendar_expiry_or_invalidation():
    request = AsyncMock(return_value=windows())
    provider = BrokerSessionCalendar(SimpleNamespace(request_session_calendar=request))
    now = datetime(2026,11,27,15,tzinfo=UTC)
    one = await provider(source(),'MNQ',now)
    one[0]['sessionClose'] = 'corrupted'
    assert (await provider(source(),'MNQ',now))[0]['sessionClose'] == '2026-11-27T18:00:00+00:00'
    request.assert_awaited_once_with({'opaqueContractKey':'native-id'},symbol='MNQ',session='RTH',session_profile=None,timestamp=now)
    provider.invalidate()
    await provider(source(),'MNQ',now)
    assert request.await_count == 2
    with pytest.raises(BrokerSessionCalendarError,match='EXPIRED'):
        await provider(source(),'MNQ',datetime(2026,12,2,tzinfo=UTC))


@pytest.mark.asyncio
async def test_conflicting_source_and_normalized_response_scope_are_rejected():
    request = AsyncMock(return_value=windows('OTHER'))
    provider = BrokerSessionCalendar(SimpleNamespace(request_session_calendar=request))
    now = datetime(2026,11,27,15,tzinfo=UTC)
    record = source()
    with pytest.raises(BrokerSessionCalendarError,match='SCOPE_MISMATCH'):
        await provider(record,'MNQ',now)
    record['metadata']['sessionCalendarSources'].append({**record['metadata']['sessionCalendarSources'][0],'session':'ETH'})
    with pytest.raises(BrokerSessionCalendarError,match='CONFLICT'):
        await provider(record,'MNQ',now)
    request.return_value = windows()
    with pytest.raises(BrokerSessionCalendarError,match='PROFILE_MISMATCH'):
        await provider(source(sessionProfile='DIFFERENT_PROFILE'),'MNQ',now)
