import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.risk_service.options_entry_service import OptionEntryService
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.canonical import utc_string, utc_datetime
from tests.orders.test_options_groups_mariadb import inputs
from src.risk_service.options_guardian import OptionGuardian


@pytest.mark.asyncio
async def test_first_review_collects_account_instead_of_requiring_warm_cache():
    target = object()
    account = SimpleNamespace(snapshot=AsyncMock(side_effect=RuntimeError('current account requested')))
    guardian = SimpleNamespace(account=account, market=SimpleNamespace(
        calendar=AsyncMock(return_value=object()), snapshot=AsyncMock(return_value=SimpleNamespace(require_fresh=lambda *args:None))), require_new_entry=lambda: None)
    policies = SimpleNamespace(policy=AsyncMock(return_value=SimpleNamespace(model_dump=lambda **kw: {})))
    service = OptionEntryService(guardian, policies=policies)
    request = SimpleNamespace(context=target, model_policy=None, assessment_phase="ENTRY", spec=SimpleNamespace(legs=[], bindings=[],
        entry_policy=SimpleNamespace(schedule=None, underlying_trigger=None, closed_bar_trigger=None, trade_date='2026-10-13', max_quote_age_ms=3000, max_leg_skew_ms=1000)))
    with patch('src.risk_service.options_entry_service.OptionEntryPolicyEvidence.model_validate'), \
            patch('src.risk_service.options_entry_service.OptionMarketCalendarQuery'), \
            patch('src.risk_service.options_entry_service.OptionMarketQuery'), \
            pytest.raises(RuntimeError, match='current account requested'):
        await service.evidence(request)
    guardian.market.calendar.assert_awaited_once()
    guardian.market.snapshot.assert_awaited_once()
    account.snapshot.assert_awaited_once_with(target, refresh=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('market_fails', [False, True])
async def test_quote_entry_overlaps_native_account_and_market_and_joins_failures(market_fails):
    refreshing, quoting, funding = asyncio.Event(), asyncio.Event(), asyncio.Event()
    finished = []
    account_result = SimpleNamespace(observation=SimpleNamespace(as_of=utc_string(datetime.now(timezone.utc))))
    quote_result = SimpleNamespace(expires_at=utc_string(datetime.now(timezone.utc)+timedelta(minutes=1)))
    async def refresh(*args, **kwargs):
        refreshing.set()
        await quoting.wait()
        await funding.wait()
        finished.append('account')
        return account_result
    async def quote(*args):
        quoting.set()
        await refreshing.wait()
        await funding.wait()
        if market_fails:
            raise RuntimeError('native quote failed')
        return quote_result
    async def costs(*args):
        funding.set()
        await refreshing.wait()
        await quoting.wait()
        return SimpleNamespace(model_dump=lambda **kw: {})
    calendar = SimpleNamespace(expires_at=utc_string(datetime.now(timezone.utc)+timedelta(minutes=1)))
    guardian = SimpleNamespace(account=SimpleNamespace(snapshot=AsyncMock(side_effect=refresh)),
        market=SimpleNamespace(calendar=AsyncMock(return_value=calendar), snapshot=AsyncMock(side_effect=quote)),
        require_new_entry=lambda: None)
    service = OptionEntryService(guardian, policies=SimpleNamespace(
        policy=AsyncMock(side_effect=costs)))
    request = SimpleNamespace(context=object(), model_policy=None, assessment_phase='ENTRY', spec=SimpleNamespace(
        legs=[], bindings=[], entry_policy=SimpleNamespace(schedule=None, underlying_trigger=None, closed_bar_trigger=None,
            trade_date='2026-10-22', max_quote_age_ms=5000, max_leg_skew_ms=1000), risk_policy=SimpleNamespace(account_snapshot_max_age_ms=5000)))
    with patch('src.risk_service.options_entry_service.OptionEntryPolicyEvidence.model_validate'), \
         patch('src.risk_service.options_entry_service.OptionMarketCalendarQuery'), \
         patch('src.risk_service.options_entry_service.OptionMarketQuery'), \
         patch('src.risk_service.options_entry_service.assess_entry', side_effect=RuntimeError('assessment reached')) as assess:
        async with asyncio.timeout(2):
            with pytest.raises(RuntimeError, match='native quote failed' if market_fails else 'assessment reached'):
                await service.evidence(request)
        assert finished == ['account']
        if market_fails:
            assess.assert_not_called()
        else:
            assert assess.call_args.args[1:3] == (account_result, quote_result)


@pytest.mark.asyncio
@pytest.mark.parametrize('old_funds',[False,True])
async def test_quote_entry_reacquires_an_expired_quote_after_slow_funds_read(old_funds):
    expired = SimpleNamespace(expires_at=utc_string(datetime.now(timezone.utc)-timedelta(seconds=1)))
    fresh = SimpleNamespace(expires_at=utc_string(datetime.now(timezone.utc)+timedelta(minutes=1)))
    calendar = SimpleNamespace(expires_at=fresh.expires_at)
    fresh_account=SimpleNamespace(observation=SimpleNamespace(as_of=utc_string(datetime.now(timezone.utc))))
    old_account=SimpleNamespace(observation=SimpleNamespace(as_of=utc_string(datetime.now(timezone.utc)-timedelta(seconds=6))))
    guardian = SimpleNamespace(account=SimpleNamespace(snapshot=AsyncMock(side_effect=[old_account if old_funds else fresh_account,fresh_account])),
        market=SimpleNamespace(calendar=AsyncMock(return_value=calendar), snapshot=AsyncMock(side_effect=[expired, fresh])),
        require_new_entry=lambda: None)
    service = OptionEntryService(guardian, policies=SimpleNamespace(
        policy=AsyncMock(return_value=SimpleNamespace(model_dump=lambda **kw: {}))))
    request = SimpleNamespace(context=object(), model_policy=None, assessment_phase='ENTRY', spec=SimpleNamespace(
        legs=[], bindings=[], entry_policy=SimpleNamespace(schedule=None, underlying_trigger=None, closed_bar_trigger=None,
            trade_date='2026-10-22', max_quote_age_ms=5000, max_leg_skew_ms=1000), risk_policy=SimpleNamespace(account_snapshot_max_age_ms=5000)))
    with patch('src.risk_service.options_entry_service.OptionEntryPolicyEvidence.model_validate'), \
         patch('src.risk_service.options_entry_service.OptionMarketCalendarQuery'), \
         patch('src.risk_service.options_entry_service.OptionMarketQuery'), \
         patch('src.risk_service.options_entry_service.assess_entry', side_effect=RuntimeError('fresh assessment')) as assess:
        with pytest.raises(RuntimeError, match='fresh assessment'):
            await service.evidence(request)
        assert guardian.market.snapshot.await_count == 2
        assert assess.call_args.args[2] is fresh
        assert expired.expires_at != fresh.expires_at
        assert guardian.account.snapshot.await_count == (2 if old_funds else 1)
        assert assess.call_args.args[1] is fresh_account


@pytest.mark.asyncio
@pytest.mark.parametrize('calculation_fails', [False, True])
async def test_model_calculation_and_account_refresh_overlap_after_qualification(calculation_fails):
    qualified, calculating, refreshing = asyncio.Event(), asyncio.Event(), asyncio.Event()
    observed = object()
    async def inputs(*args):
        qualified.set()
        return SimpleNamespace(expires_at=utc_string(datetime.now(timezone.utc)+timedelta(minutes=1)))
    async def calculate(*args):
        assert qualified.is_set()
        calculating.set()
        await refreshing.wait()
        if calculation_fails:
            raise RuntimeError('calculation failed')
        return SimpleNamespace(inputs=SimpleNamespace(market=object()))
    completed = []
    async def refresh(*args, **kwargs):
        assert qualified.is_set()
        refreshing.set()
        await calculating.wait()
        completed.append('account')
        return observed
    account = SimpleNamespace(snapshot=AsyncMock(side_effect=refresh))
    guardian = SimpleNamespace(account=account, market=SimpleNamespace(calendar=AsyncMock(return_value=SimpleNamespace(
        expires_at=utc_string(datetime.now(timezone.utc)+timedelta(minutes=1))))),
        require_new_entry=lambda: None)
    service = OptionEntryService(guardian, policies=SimpleNamespace(
        policy=AsyncMock(return_value=SimpleNamespace(model_dump=lambda **kw: {}))))
    request = SimpleNamespace(context=object(), model_policy=object(), assessment_phase='ENTRY',
        spec=SimpleNamespace(legs=[], bindings=[], entry_policy=SimpleNamespace(schedule=None,
            underlying_trigger=None, closed_bar_trigger=None, trade_date='2026-10-13')))
    with patch('src.risk_service.options_entry_service.OptionEntryPolicyEvidence.model_validate'), \
            patch('src.risk_service.options_entry_service.OptionMarketCalendarQuery'), \
            patch('src.risk_service.options_model_entry.collect_model_inputs', side_effect=inputs), \
            patch('src.risk_service.options_model_entry.calculate_model_evidence', side_effect=calculate), \
            patch('src.risk_service.options_entry_service.assess_entry', side_effect=RuntimeError('assessment reached')) as assess:
        async with asyncio.timeout(2):
            with pytest.raises(RuntimeError, match='calculation failed' if calculation_fails else 'assessment reached'):
                await service.evidence(request)
        assert completed == ['account']
        account.snapshot.assert_awaited_once_with(request.context, refresh=True)
        if calculation_fails:
            assess.assert_not_called()
        else:
            assert assess.call_args.args[1] is observed


@pytest.mark.asyncio
async def test_expired_model_inputs_are_reacquired_after_slow_account_without_renewing_old_quotes():
    original = SimpleNamespace(market=object(), expires_at=utc_string(datetime.now(timezone.utc)+timedelta(milliseconds=50)))
    fresh = SimpleNamespace(market=object(), expires_at=utc_string(datetime.now(timezone.utc)+timedelta(minutes=1)))
    acquired = AsyncMock(side_effect=[original, fresh])
    async def calculate(inputs, *args):
        return SimpleNamespace(inputs=inputs)
    async def account(*args, **kwargs):
        await asyncio.sleep(0.1)
        return object()
    calendar = SimpleNamespace(expires_at=utc_string(datetime.now(timezone.utc)+timedelta(minutes=1)))
    guardian = SimpleNamespace(account=SimpleNamespace(snapshot=AsyncMock(side_effect=account)),
        market=SimpleNamespace(calendar=AsyncMock(return_value=calendar)), require_new_entry=lambda: None)
    service = OptionEntryService(guardian, policies=SimpleNamespace(policy=AsyncMock(return_value=SimpleNamespace(model_dump=lambda **kw: {}))))
    request = SimpleNamespace(context=object(), model_policy=object(), assessment_phase='ENTRY',
        spec=SimpleNamespace(legs=[], bindings=[], entry_policy=SimpleNamespace(schedule=None, underlying_trigger=None, closed_bar_trigger=None, trade_date='2026-10-16')))
    with patch('src.risk_service.options_entry_service.OptionEntryPolicyEvidence.model_validate'), \
         patch('src.risk_service.options_entry_service.OptionMarketCalendarQuery'), \
         patch('src.risk_service.options_model_entry.collect_model_inputs', acquired), \
         patch('src.risk_service.options_model_entry.calculate_model_evidence', AsyncMock(side_effect=calculate)) as calculated, \
         patch('src.risk_service.options_entry_service.assess_entry', side_effect=RuntimeError('fresh assessment')) as assess:
        with pytest.raises(RuntimeError, match='fresh assessment'):
            await service.evidence(request)
        assert acquired.await_count == calculated.await_count == 2
        assert assess.call_args.args[2] is fresh.market
        assert assess.call_args.kwargs['model'].inputs is fresh
        assert original.market is not fresh.market
        assert utc_datetime(original.expires_at) < datetime.now(timezone.utc)
        guardian.account.snapshot.assert_awaited_once()
