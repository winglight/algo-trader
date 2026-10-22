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
        calendar=AsyncMock(return_value=object()), snapshot=AsyncMock(return_value=object())), require_new_entry=lambda: None)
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
    refreshing, quoting = asyncio.Event(), asyncio.Event()
    finished = []
    account_result = SimpleNamespace(observation=SimpleNamespace(as_of=utc_string(datetime.now(timezone.utc))))
    quote_result = SimpleNamespace(expires_at=utc_string(datetime.now(timezone.utc)+timedelta(minutes=1)))
    async def refresh(*args, **kwargs):
        refreshing.set()
        await quoting.wait()
        finished.append('account')
        return account_result
    async def quote(*args):
        quoting.set()
        await refreshing.wait()
        if market_fails:
            raise RuntimeError('native quote failed')
        return quote_result
    calendar = SimpleNamespace(expires_at=utc_string(datetime.now(timezone.utc)+timedelta(minutes=1)))
    guardian = SimpleNamespace(account=SimpleNamespace(snapshot=AsyncMock(side_effect=refresh)),
        market=SimpleNamespace(calendar=AsyncMock(return_value=calendar), snapshot=AsyncMock(side_effect=quote)),
        require_new_entry=lambda: None)
    service = OptionEntryService(guardian, policies=SimpleNamespace(
        policy=AsyncMock(return_value=SimpleNamespace(model_dump=lambda **kw: {}))))
    request = SimpleNamespace(context=object(), model_policy=None, assessment_phase='ENTRY', spec=SimpleNamespace(
        legs=[], bindings=[], entry_policy=SimpleNamespace(schedule=None, underlying_trigger=None, closed_bar_trigger=None,
            trade_date='2026-10-22', max_quote_age_ms=5000, max_leg_skew_ms=1000)))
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
async def test_quote_entry_reacquires_an_expired_quote_after_slow_funds_read():
    expired = SimpleNamespace(expires_at=utc_string(datetime.now(timezone.utc)-timedelta(seconds=1)))
    fresh = SimpleNamespace(expires_at=utc_string(datetime.now(timezone.utc)+timedelta(minutes=1)))
    calendar = SimpleNamespace(expires_at=fresh.expires_at)
    guardian = SimpleNamespace(account=SimpleNamespace(snapshot=AsyncMock(return_value=SimpleNamespace(
        observation=SimpleNamespace(as_of=utc_string(datetime.now(timezone.utc)))))),
        market=SimpleNamespace(calendar=AsyncMock(return_value=calendar), snapshot=AsyncMock(side_effect=[expired, fresh])),
        require_new_entry=lambda: None)
    service = OptionEntryService(guardian, policies=SimpleNamespace(
        policy=AsyncMock(return_value=SimpleNamespace(model_dump=lambda **kw: {}))))
    request = SimpleNamespace(context=object(), model_policy=None, assessment_phase='ENTRY', spec=SimpleNamespace(
        legs=[], bindings=[], entry_policy=SimpleNamespace(schedule=None, underlying_trigger=None, closed_bar_trigger=None,
            trade_date='2026-10-22', max_quote_age_ms=5000, max_leg_skew_ms=1000)))
    with patch('src.risk_service.options_entry_service.OptionEntryPolicyEvidence.model_validate'), \
         patch('src.risk_service.options_entry_service.OptionMarketCalendarQuery'), \
         patch('src.risk_service.options_entry_service.OptionMarketQuery'), \
         patch('src.risk_service.options_entry_service.assess_entry', side_effect=RuntimeError('fresh assessment')) as assess:
        with pytest.raises(RuntimeError, match='fresh assessment'):
            await service.evidence(request)
        assert guardian.market.snapshot.await_count == 2
        assert assess.call_args.args[2] is fresh
        assert expired.expires_at != fresh.expires_at
        guardian.account.snapshot.assert_awaited_once()


@pytest.mark.asyncio
async def test_slow_quote_collection_refreshes_original_funds_once_before_freezing_command():
    old = SimpleNamespace(observation=SimpleNamespace(as_of=utc_string(datetime.now(timezone.utc)-timedelta(seconds=4))))
    fresh = SimpleNamespace(observation=SimpleNamespace(as_of=utc_string(datetime.now(timezone.utc))))
    market = SimpleNamespace(expires_at=utc_string(datetime.now(timezone.utc)+timedelta(seconds=5)))
    guardian = SimpleNamespace(account=SimpleNamespace(snapshot=AsyncMock(side_effect=[old, fresh])),
        market=SimpleNamespace(calendar=AsyncMock(return_value=market), snapshot=AsyncMock(return_value=market)),
        require_new_entry=lambda: None)
    service = OptionEntryService(guardian, policies=SimpleNamespace(
        policy=AsyncMock(return_value=SimpleNamespace(model_dump=lambda **kw: {}))))
    request = SimpleNamespace(context=object(), model_policy=None, assessment_phase='ENTRY', spec=SimpleNamespace(
        legs=[], bindings=[], entry_policy=SimpleNamespace(schedule=None, underlying_trigger=None, closed_bar_trigger=None,
            trade_date='2026-10-22', max_quote_age_ms=5000, max_leg_skew_ms=1000)))
    retained = old.observation.as_of
    with patch('src.risk_service.options_entry_service.OptionEntryPolicyEvidence.model_validate'), \
         patch('src.risk_service.options_entry_service.OptionMarketCalendarQuery'), \
         patch('src.risk_service.options_entry_service.OptionMarketQuery'), \
         patch('src.risk_service.options_entry_service.assess_entry', side_effect=RuntimeError('fresh funds assessed')) as assess:
        with pytest.raises(RuntimeError, match='fresh funds assessed'):
            await service.evidence(request)
        assert guardian.account.snapshot.await_count == 2
        guardian.market.snapshot.assert_awaited_once()
        assert assess.call_args.args[1] is fresh
        assert old.observation.as_of == retained


@pytest.mark.asyncio
async def test_expired_quote_is_reacquired_before_final_native_funds_refresh():
    old = SimpleNamespace(observation=SimpleNamespace(as_of=utc_string(datetime.now(timezone.utc)-timedelta(seconds=4))))
    fresh = SimpleNamespace(observation=SimpleNamespace(as_of=utc_string(datetime.now(timezone.utc))))
    expired = SimpleNamespace(expires_at=utc_string(datetime.now(timezone.utc)-timedelta(seconds=1)))
    current = SimpleNamespace(expires_at=utc_string(datetime.now(timezone.utc)+timedelta(seconds=5)))
    sequence = []
    async def refreshed_quote(*args):
        sequence.append('final quote')
        return current
    async def refreshed_funds(*args, **kwargs):
        assert sequence == ['final quote']
        sequence.append('final funds')
        return fresh
    guardian = SimpleNamespace(account=SimpleNamespace(snapshot=AsyncMock(side_effect=[old, fresh])),
        market=SimpleNamespace(calendar=AsyncMock(return_value=current), snapshot=AsyncMock(side_effect=[expired, current])),
        require_new_entry=lambda: None)
    # The first calls overlap; only the second native read's ordering matters.
    async def account(*args, **kwargs):
        if not getattr(account, 'called', False):
            account.called = True
            return old
        return await refreshed_funds(*args, **kwargs)
    async def market(*args):
        if not getattr(market, 'called', False):
            market.called = True
            return expired
        return await refreshed_quote(*args)
    guardian.account.snapshot = AsyncMock(side_effect=account)
    guardian.market.snapshot = AsyncMock(side_effect=market)
    service = OptionEntryService(guardian, policies=SimpleNamespace(
        policy=AsyncMock(return_value=SimpleNamespace(model_dump=lambda **kw: {}))))
    request = SimpleNamespace(context=object(), model_policy=None, assessment_phase='ENTRY', spec=SimpleNamespace(
        legs=[], bindings=[], entry_policy=SimpleNamespace(schedule=None, underlying_trigger=None, closed_bar_trigger=None,
            trade_date='2026-10-22', max_quote_age_ms=5000, max_leg_skew_ms=1000)))
    with patch('src.risk_service.options_entry_service.OptionEntryPolicyEvidence.model_validate'), \
         patch('src.risk_service.options_entry_service.OptionMarketCalendarQuery'), \
         patch('src.risk_service.options_entry_service.OptionMarketQuery'), \
         patch('src.risk_service.options_entry_service.assess_entry', side_effect=RuntimeError('final inputs assessed')) as assess:
        with pytest.raises(RuntimeError, match='final inputs assessed'):
            await service.evidence(request)
        assert sequence == ['final quote', 'final funds']
        assert assess.call_args.args[1:3] == (fresh, current)
        assert guardian.account.snapshot.await_count == guardian.market.snapshot.await_count == 2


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
async def test_preparation_never_spends_writer_lease_lifetime_on_slow_account_acquisition():
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='account', profile_id='profile', expected_generation=1)
    spec, command = inputs(target)
    request = OptionEntryRequest(context=target, command_id='prepare', round_id=command.order_group.round_id,
        order_group_id=command.order_group.order_group_id, intent_id=command.order_group.intent_id, spec=spec)
    calls = []
    async def evidence(request):
        calls.append('account/market evidence')
        return object()
    async def claim(*args):
        calls.append('writer claim')
        raise RuntimeError('fresh writer claim reached')
    orders = SimpleNamespace(claim_writer=AsyncMock(side_effect=claim))
    guardian = OptionGuardian(SimpleNamespace(session_id=lambda *args: 'session'), orders=orders, instance_id='guardian')
    service = OptionEntryService(guardian, policies=None)
    service.previous = AsyncMock(return_value=None)
    service.evidence = evidence
    with pytest.raises(RuntimeError, match='fresh writer claim reached'):
        await service.prepare(request)
    assert calls == ['account/market evidence', 'writer claim']
    async def failed(request):
        raise RuntimeError('account unavailable')
    service.evidence = failed
    orders.claim_writer.reset_mock()
    with pytest.raises(RuntimeError, match='account unavailable'):
        await service.prepare(request)
    orders.claim_writer.assert_not_awaited()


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
