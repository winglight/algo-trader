"""Slow native source acquisition must refresh evidence, never its timestamps."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import pytest

from ati_shared_sdk.common.options.canonical import utc_datetime, utc_string
from src.risk_service.options_entry_service import refresh_quote_cohort


NOW = datetime(2026, 11, 13, 15, 22, 45, tzinfo=timezone.utc)


def policy(at):
    values = dict(method='BROKER_WHAT_IF', as_of=utc_string(at), expires_at=utc_string(at+timedelta(seconds=30)))
    return N(**values, model_dump=lambda **kw: dict(values))


def fixture():
    clock = [NOW]
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]
    account = N(observation=N(as_of=utc_string(NOW)))
    market = N(expires_at=utc_string(NOW+timedelta(seconds=3)))
    old = policy(NOW-timedelta(seconds=10))
    request = N(context=object(), spec=N(risk_policy=N(account_snapshot_max_age_ms=5000)))
    service = N(guardian=N(account=N(snapshot=AsyncMock()), market=N(snapshot=AsyncMock())),
        policies=N(policy=AsyncMock(return_value=policy(NOW))))
    return clock, Clock, request, service, account, market, old


@pytest.mark.asyncio
async def test_cost_completed_before_slow_funds_is_actually_reacquired_with_original_clocks_retained():
    clock, Clock, request, service, account, market, old = fixture()
    # Three-second-old funds remain inside the user's actual five-second limit.
    account.observation.as_of = utc_string(NOW-timedelta(seconds=3))
    original = old.model_dump()
    with patch('src.risk_service.options_entry_service.datetime', Clock), \
         patch('src.risk_service.options_entry_service.OptionEntryPolicyEvidence.model_validate', side_effect=lambda wire: N(**wire)):
        funds, quotes, costs = await refresh_quote_cohort(service, request, 'query', account, market, old)
    service.policies.policy.assert_awaited_once_with(request)
    service.guardian.account.snapshot.assert_not_awaited()
    service.guardian.market.snapshot.assert_not_awaited()
    assert funds is account and quotes is market and costs.as_of == utc_string(NOW)
    assert old.model_dump() == original


@pytest.mark.asyncio
async def test_slow_new_costs_refresh_only_newly_expired_funds_and_quotes_as_a_joined_cohort():
    clock, Clock, request, service, account, market, old = fixture()
    account.observation.as_of = utc_string(NOW-timedelta(seconds=3))
    quoting, funding = asyncio.Event(), asyncio.Event()
    async def costs(*args):
        clock[0] += timedelta(seconds=4)
        return policy(clock[0])
    async def funds(*args, **kwargs):
        funding.set()
        await quoting.wait()
        return N(observation=N(as_of=utc_string(clock[0])))
    async def quote(*args):
        quoting.set()
        await funding.wait()
        return N(expires_at=utc_string(clock[0]+timedelta(seconds=3)))
    service.policies.policy.side_effect = costs
    service.guardian.account.snapshot.side_effect = funds
    service.guardian.market.snapshot.side_effect = quote
    originals = (account.observation.as_of, market.expires_at, old.as_of)
    with patch('src.risk_service.options_entry_service.datetime', Clock), \
         patch('src.risk_service.options_entry_service.OptionEntryPolicyEvidence.model_validate', side_effect=lambda wire: N(**wire)):
        async with asyncio.timeout(1):
            funds, quotes, fees = await refresh_quote_cohort(service, request, 'query', account, market, old)
    service.policies.policy.assert_awaited_once_with(request)
    service.guardian.account.snapshot.assert_awaited_once_with(request.context, refresh=True)
    service.guardian.market.snapshot.assert_awaited_once_with('query')
    assert (account.observation.as_of, market.expires_at, old.as_of) == originals
    assert utc_datetime(funds.observation.as_of) == clock[0]
    assert utc_datetime(quotes.expires_at) > clock[0]
    assert clock[0]-utc_datetime(fees.as_of) < timedelta(seconds=5)


@pytest.mark.asyncio
async def test_repeated_stale_sources_are_bounded_and_return_unmodified_for_strict_assessment_to_reject():
    clock, Clock, request, service, account, market, old = fixture()
    account.observation.as_of = utc_string(NOW-timedelta(seconds=6))
    market.expires_at = utc_string(NOW-timedelta(seconds=1))
    service.guardian.account.snapshot.return_value = account
    service.guardian.market.snapshot.return_value = market
    service.policies.policy.return_value = old
    originals = (account.observation.as_of, market.expires_at, old.as_of, old.expires_at)
    with patch('src.risk_service.options_entry_service.datetime', Clock), \
         patch('src.risk_service.options_entry_service.OptionEntryPolicyEvidence.model_validate', side_effect=lambda wire: N(**wire)):
        result = await refresh_quote_cohort(service, request, 'query', account, market, old)
    assert service.guardian.account.snapshot.await_count == 2
    assert service.guardian.market.snapshot.await_count == 2
    assert service.policies.policy.await_count == 2
    assert (result[0].observation.as_of, result[1].expires_at, result[2].as_of, result[2].expires_at) == originals
    assert clock[0]-utc_datetime(result[2].as_of) > timedelta(seconds=5)


@pytest.mark.asyncio
async def test_a_real_source_error_is_preserved_and_all_parallel_reads_finish():
    clock, Clock, request, service, account, market, old = fixture()
    account.observation.as_of = utc_string(NOW-timedelta(seconds=6))
    market.expires_at = utc_string(NOW-timedelta(seconds=1))
    completed = []
    async def funds(*args, **kwargs):
        raise RuntimeError('native funds unavailable')
    async def quote(*args):
        await asyncio.sleep(0)
        completed.append('quote')
        return market
    async def costs(*args):
        await asyncio.sleep(0)
        completed.append('costs')
        return old
    service.guardian.account.snapshot.side_effect = funds
    service.guardian.market.snapshot.side_effect = quote
    service.policies.policy.side_effect = costs
    with patch('src.risk_service.options_entry_service.datetime', Clock), pytest.raises(RuntimeError, match='native funds unavailable'):
        await refresh_quote_cohort(service, request, 'query', account, market, old)
    assert sorted(completed) == ['costs', 'quote']



@pytest.mark.asyncio
@pytest.mark.parametrize('method', ['NATIVE_OPEN_REGISTERED_FEES', 'NATIVE_OPEN_BROKER_OBSERVED'])
async def test_native_open_uses_the_same_bounded_source_refresh(method):
    clock, Clock, request, service, account, market, old = fixture()
    old = N(method=method,as_of=old.as_of,expires_at=old.expires_at)
    old.model_dump=lambda **kw:dict(method=old.method,as_of=old.as_of,expires_at=old.expires_at)
    with patch('src.risk_service.options_entry_service.datetime', Clock), \
         patch('src.risk_service.options_entry_service.OptionEntryPolicyEvidence.model_validate', side_effect=lambda wire:N(**wire)):
        _,_,costs=await refresh_quote_cohort(service,request,'query',account,market,old)
    service.policies.policy.assert_awaited_once_with(request)
    assert costs.as_of == utc_string(NOW) and old.as_of != costs.as_of
