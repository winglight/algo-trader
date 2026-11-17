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
from src.risk_service.options_entry_service import opening_command_expiry


@pytest.mark.asyncio
@pytest.mark.parametrize('fail_account',[False,True])
async def test_claim_joins_independent_current_sources_without_spending_funds_ttl_serially(fail_account):
    entered={key:asyncio.Event() for key in ('account','orders')}
    finished=[]
    async def read(key):
        entered[key].set()
        await asyncio.gather(*(event.wait() for event in entered.values()))
        finished.append(key)
        if key=='account' and fail_account:raise RuntimeError('Native account unavailable')
        return SimpleNamespace(require_fresh=lambda *args:None) if key=='account' else object()
    details=SimpleNamespace(entry_authorization=None,spec=SimpleNamespace(basket_id='basket'),
        session=SimpleNamespace(execution_target=object(),protection_session_id='session',round_id='round',
            plan_hash='hash',guardian_epoch=1))
    repository=SimpleNamespace(get=AsyncMock(return_value=details),record_inputs=AsyncMock(return_value=details))
    async def account_read(*a,**k):return await read('account')
    async def orders_read(*a):return await read('orders')
    guardian=OptionGuardian(repository,account=SimpleNamespace(snapshot=AsyncMock(side_effect=account_read)),
        orders=SimpleNamespace(protection_snapshot=AsyncMock(side_effect=orders_read)))
    command=SimpleNamespace(order_group=SimpleNamespace(protection_session_id='session',execution_target=object()))
    with patch('src.risk_service.options_guardian.ProtectionOrdersQuery'),patch(
        'src.risk_service.options_entry.entry_authority',AsyncMock()) as authority:
        async with asyncio.timeout(2):
            if fail_account:
                with pytest.raises(RuntimeError,match='Native account unavailable'):
                    await guardian.entry_authority(command,expected_version=1)
                repository.record_inputs.assert_not_awaited()
                authority.assert_not_awaited()
            else:
                await guardian.entry_authority(command,expected_version=1)
                repository.record_inputs.assert_awaited_once()
    assert set(finished)=={'account','orders'}


@pytest.mark.asyncio
async def test_claim_recaptures_one_newer_scoped_orders_proof_after_a_recording_race():
    from ati_shared_sdk.common.options.errors import OptionDomainError
    target=object()
    details=SimpleNamespace(entry_authorization=None,spec=SimpleNamespace(basket_id='basket'),
        session=SimpleNamespace(execution_target=target,protection_session_id='session',round_id='round',
            plan_hash='hash',guardian_epoch=1))
    account,older,newer=SimpleNamespace(require_fresh=lambda *args:None),object(),object()
    repository=SimpleNamespace(get=AsyncMock(return_value=details),record_inputs=AsyncMock(side_effect=[
        OptionDomainError('PROTECTION_EVIDENCE_STALE','Newer native proof recorded'),details]))
    guardian=OptionGuardian(repository,account=SimpleNamespace(snapshot=AsyncMock(return_value=account)),
        orders=SimpleNamespace(protection_snapshot=AsyncMock(side_effect=[older,newer])))
    command=SimpleNamespace(order_group=SimpleNamespace(protection_session_id='session',execution_target=target))
    with patch('src.risk_service.options_guardian.ProtectionOrdersQuery'),patch(
        'src.risk_service.options_entry.entry_authority',AsyncMock()) as authority:
        await guardian.entry_authority(command,expected_version=1)
    assert guardian.orders.protection_snapshot.await_count==2
    assert [call.args for call in repository.record_inputs.await_args_list]==[(older,account),(newer,account)]
    authority.assert_awaited_once_with(repository,command,account,expected_version=1,orders=None)


@pytest.mark.parametrize('dynamic', [False, True])
def test_fixed_limit_handoff_keeps_source_expiry_and_writer_deadline_separate(dynamic):
    now = datetime.now(timezone.utc)
    source_expiry = utc_string(now+timedelta(seconds=1))
    lease_expiry = utc_string(now+timedelta(seconds=15))
    request = SimpleNamespace(model_policy=object() if dynamic else None, entry_expires_at=None,
        spec=SimpleNamespace(valuation_scenario=None, entry_policy=SimpleNamespace(
            underlying_trigger=None, closed_bar_trigger=None)))
    evidence = SimpleNamespace(evaluated_at=utc_string(now), expires_at=source_expiry,
        calendar=SimpleNamespace(query=SimpleNamespace(trade_date='2026-10-22'),
            expires_at=utc_string(now+timedelta(minutes=5)), entry_deadline=utc_string(now+timedelta(minutes=5))),
        policy=SimpleNamespace(expires_at=utc_string(now+timedelta(minutes=5))))
    with patch('src.risk_service.options_entry_service.entry_window', return_value=(now-timedelta(minutes=1), now+timedelta(minutes=5))):
        assert opening_command_expiry(request, evidence, SimpleNamespace(expires_at=lease_expiry)) == (utc_datetime(source_expiry) if dynamic else now+timedelta(seconds=30))
        request.entry_expires_at=utc_string(now+timedelta(milliseconds=500))
        assert opening_command_expiry(request, evidence, SimpleNamespace(expires_at=lease_expiry)) == utc_datetime(request.entry_expires_at)
    assert evidence.expires_at == source_expiry


@pytest.mark.asyncio
@pytest.mark.parametrize('expected_version', [None, 1])
async def test_entry_claim_refreshes_funds_but_native_authority_keeps_the_checked_cache(expected_version):
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='account', profile_id='profile', expected_generation=1)
    details = SimpleNamespace(entry_authorization=None, spec=SimpleNamespace(basket_id='basket'), session=SimpleNamespace(
        execution_target=target, protection_session_id='session', round_id='round', plan_hash='a'*64, guardian_epoch=1))
    account = SimpleNamespace(snapshot=AsyncMock(return_value=SimpleNamespace(require_fresh=lambda *args:None)))
    repository = SimpleNamespace(get=AsyncMock(return_value=details), record_inputs=AsyncMock(return_value=details))
    orders = SimpleNamespace(protection_snapshot=AsyncMock(return_value=SimpleNamespace(require_fresh=lambda *args:None)))
    guardian = OptionGuardian(repository, account=account, orders=orders, instance_id='guardian')
    command = SimpleNamespace(order_group=SimpleNamespace(protection_session_id='session', execution_target=target))
    result = object()
    with patch('src.risk_service.options_entry.entry_authority', AsyncMock(return_value=result)) as authority:
        assert await guardian.entry_authority(command, expected_version=expected_version) is result
        account.snapshot.assert_awaited_once_with(target, refresh=expected_version is not None)
        authority.assert_awaited_once_with(repository, command, account.snapshot.return_value,
            expected_version=expected_version, orders=None)
        if expected_version is None:
            repository.record_inputs.assert_not_awaited()
            orders.protection_snapshot.assert_not_awaited()
        else:
            orders.protection_snapshot.assert_awaited_once()
            repository.record_inputs.assert_awaited_once_with(orders.protection_snapshot.return_value,
                account.snapshot.return_value, owner='guardian', epoch=1)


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
