from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget, OptionExecutionSpec, ProtectionSession
from ati_shared_sdk.common.options.protection import ProtectionCloseRequest, ProtectionDetails, ProtectionTighten
from ati_shared_sdk.common.options.profit_target_trail import ProfitTargetTrail
from ati_shared_sdk.common.options.trail_mode import ProtectionTrailToggle
from src.risk_service.options_protection import OptionProtectionRepository
from tests.orders.test_options_groups_mariadb import inputs


def fixture():
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='synthetic', profile_id='fixture', expected_generation=1)
    spec, _ = inputs(target)
    now = datetime.now(timezone.utc)
    details = ProtectionDetails(spec=spec, session=ProtectionSession(
        protection_session_id='session', round_id='round', plan_hash=content_hash('OptionExecutionSpec', spec.model_dump(mode='json')),
        execution_target=target, status='PREPARED', actual_legs=[], effective_stop_value='1', highwater_value=None,
        guardian_owner='guardian', guardian_epoch=1, lease_expires_at=utc_string(now+timedelta(seconds=15)),
        active_close_group_id=None, orders_checkpoint='orders', account_checkpoint='account', resource_version=1),
        reservation_id=None, health_reasons=[], active_close_intent_id=None, close_reason=None, requested_groups=None)
    payload = details.model_dump(mode='json')
    row = dict(payload=canonical_bytes(payload).decode(), payload_hash=digest(payload), account_key=account_key(target),
        round_id='round', resource_version=1, status='PREPARED', session_id='session')
    exposure = N(sessions=None, _row=AsyncMock(return_value=row))
    return OptionProtectionRepository(exposure), row, details, target, now


@pytest.mark.asyncio
async def test_identical_bytes_reuse_validation_but_not_database_read_or_current_writer_checks():
    repository, row, original, target, now = fixture()
    with patch.object(ProtectionDetails, 'model_validate', wraps=ProtectionDetails.model_validate) as validate:
        first = await repository._read(None, 'session', target)
        first.health_reasons.append('CALLER_MUTATION')
        second = await repository._read(None, 'session', target)
        assert validate.call_count == 1
        assert repository.exposure._row.await_count == 2
        assert second == original and second is not first
        repository._now = AsyncMock(return_value=now+timedelta(seconds=16))
        with pytest.raises(OptionDomainError, match='WRITER_FENCED'):
            await repository._writer(None, second, 'guardian', 1)
        row['resource_version'] = 2
        with pytest.raises(OptionDomainError, match='PROTECTION_STATE_CONFLICT'):
            await repository._read(None, 'session', target)


@pytest.mark.asyncio
async def test_changed_bytes_cannot_reuse_a_hash_or_hide_changed_scope():
    repository, row, original, target, _ = fixture()
    await repository._read(None, 'session', target)
    payload = original.model_dump(mode='json')
    payload['health_reasons'] = ['CHANGED']
    row['payload'] = canonical_bytes(payload).decode()
    with pytest.raises(OptionDomainError, match='PROTECTION_STATE_CONFLICT'):
        await repository._read(None, 'session', target)
    row['payload_hash'] = digest(payload)
    assert (await repository._read(None, 'session', target)).health_reasons == ['CHANGED']
    with pytest.raises(OptionDomainError, match='EXECUTION_TARGET_CHANGED'):
        await repository._read(None, 'session', target.model_copy(update={'account_id': 'different'}))


@pytest.mark.asyncio
async def test_uncommitted_cached_write_cannot_replace_database_state():
    repository, row, original, target, _ = fixture()
    changed = repository._change(original, health_reasons=['NEW'])
    wire = changed.model_dump(mode='json')
    repository._remember('session', digest(wire), canonical_bytes(wire).decode(), changed)
    assert await repository._read(None, 'session', target) == original
    assert changed.session.resource_version == 2 and original.session.resource_version == 1
    with pytest.raises((ValidationError, OptionDomainError)):
        repository._change(original, session={'status': 'INVALID'})


def test_validation_cache_has_a_fixed_bound():
    repository, row, original, _, _ = fixture()
    for i in range(40):
        repository._remember(str(i), row['payload_hash'], row['payload'], original)
    assert len(repository._validated) == 32


@pytest.mark.asyncio
async def test_after_target_switch_on_working_open_and_held_position_uses_same_revision():
    repository, _, current, target, now = fixture()
    policy = current.spec.exit_policy.model_copy(update={'take_profit_value': '3',
        'due_at': utc_string(now + timedelta(hours=1))})
    current = repository._change(current, exit_policy_override=policy)

    async def command(_, __, ___, body, callback):
        return await callback(None)

    async def save(_, details, kind):
        nonlocal current
        current = details
        return details

    repository._command = command
    repository._save = save
    repository._read = AsyncMock(side_effect=lambda *args: current)
    repository._now = AsyncMock(return_value=now)

    request = dict(context=target, command_id='toggle-on', expected_revision=0, enabled=True)
    opened = await repository.set_trail('session', ProtectionTrailToggle(**request, kind='AFTER_PROFIT_TARGET'))
    assert opened.profit_target_trail.enabled and opened.trail_revision == 1
    assert not opened.trail_activation_pending
    with pytest.raises(OptionDomainError, match='TRAIL_REVISION_CHANGED'):
        await repository.set_trail('session', ProtectionTrailToggle(**request))
    with pytest.raises(OptionDomainError, match='PROFIT_TARGET_TRAIL_UNAVAILABLE'):
        await repository.set_trail('session', ProtectionTrailToggle(**{**request, 'expected_revision': 1}))

    current = repository._change(current, session={'status': 'ARMED', 'effective_stop_value': '2.5'},
        profit_target_trail=ProfitTargetTrail(enabled=True, stop='2.5', distance='0.7', peak='3.2'))
    stopped = await repository.set_trail('session', ProtectionTrailToggle(context=target, command_id='toggle-off',
        expected_revision=1, enabled=False, kind='AFTER_PROFIT_TARGET'))
    assert stopped.trail_revision == 2 and stopped.session.effective_stop_value == '2.5'
    assert stopped.profit_target_trail.stop == '2.5' and stopped.profit_target_trail.distance is None


@pytest.mark.asyncio
@pytest.mark.parametrize('peak,active_stop,expected_stop', [
    (None, None, '1.1'),
    ('1.85', '1.05', '1.1'),
    ('2.4', '1.6', '1.6'),
])
async def test_revising_sl_tp_retains_opted_in_after_target_trail(peak, active_stop, expected_stop):
    repository, _, original, target, now = fixture()
    raw = original.spec.model_dump(mode='json')
    raw['confirmation']['manual_override_reason'] = 'USER_FIXED_PER_LEG_LIMIT_PRICES'
    raw['exit_policy']['rule'] = dict(mode='any', underlying_direction=None, underlying_stop=None, keep_take_profit=True,
        leg_prices=[dict(leg_id=raw['legs'][0]['leg_id'], entry='2', stop='1.8', take_profit='2.2'),
                    dict(leg_id=raw['legs'][1]['leg_id'], entry='0.7', stop='0.8', take_profit='0.5')])
    spec = OptionExecutionSpec.model_validate(raw)
    tracking = peak is not None
    delayed = ProfitTargetTrail(enabled=True, distance='0.8' if tracking else None,
        peak=peak, stop=active_stop,
        quote_times={spec.legs[0].contract.contract_id: utc_string(now)} if tracking else {})
    current = repository._change(original, spec=spec, profit_target_trail=delayed, trailing_active=tracking,
        session=dict(status='ARMED', plan_hash=content_hash('OptionExecutionSpec', spec.model_dump(mode='json')),
                     effective_stop_value=active_stop or '1', highwater_value=delayed.peak))
    repository._read = AsyncMock(return_value=current)
    repository._save = AsyncMock(side_effect=lambda _, details, __: details)

    async def command(_, __, ___, ____, apply):
        return await apply(object())

    repository._command = command
    revised = spec.exit_policy.model_dump(mode='json')
    revised.update(initial_stop_value='1.1', take_profit_value='1.9')
    revised['rule']['leg_prices'][0].update(stop='1.9', take_profit='2.4')
    result = await repository.change('session', ProtectionTighten(context=target, command_id='revise-protection',
        expected_version=current.session.resource_version, reason='USER', new_stop_value='1.1', exit_policy=revised,
        price_revision=True, rule_revision=True))

    assert result.exit_policy_override.take_profit_value == '1.9'
    assert result.exit_policy_override.rule.leg_prices[0].take_profit == '2.4'
    assert result.session.effective_stop_value == expected_stop
    assert result.session.highwater_value == delayed.peak
    assert result.trailing_active == tracking
    assert result.trail_revision == current.trail_revision
    assert result.profit_target_trail == delayed.model_copy(update={'stop': expected_stop if tracking else None})


@pytest.mark.asyncio
@pytest.mark.parametrize('request_day', ['previous', 'current'])
async def test_only_a_fresh_manual_request_reactivates_an_expired_intraday_exit(request_day):
    repository, _, original, target, _ = fixture()
    now = datetime(2026, 12, 9, 15, tzinfo=timezone.utc)
    policy = original.spec.exit_policy.model_copy(update={'overnight': 'DENY', 'due_at': '2026-12-08T20:45:00Z'})
    previous = original.model_copy(update={'active_close_intent_id': 'close-old', 'close_reason': 'TIME',
        'exit_policy_override': policy, 'health_reasons': ['EXIT_SESSION_EXPIRED']})
    repository._read = AsyncMock(return_value=previous)
    repository._now = AsyncMock(return_value=now)
    repository._save = AsyncMock(side_effect=lambda _, details, __: details)

    async def command(_, __, ___, ____, apply):
        return await apply(object())

    repository._command = command
    sent_at = utc_string(now if request_day == 'current' else now - timedelta(days=1))
    request = ProtectionCloseRequest(context=target, command_id='user-close', expected_version=1,
                                     reason='USER', requested_at=sent_at)
    result = await repository.change('session', request)
    assert result.active_close_intent_id == 'close-old'
    if request_day == 'current':
        assert result.intraday_close_requested_at == sent_at
        assert 'EXIT_SESSION_EXPIRED' not in result.health_reasons
        assert result.close_reason == 'USER'
    else:
        assert result.intraday_close_requested_at is None
        assert 'EXIT_SESSION_EXPIRED' in result.health_reasons


@pytest.mark.asyncio
@pytest.mark.parametrize('kind, journaled', [
    ('GUARDIAN_LEASE_OBSERVED', False),
    ('PROTECTION_INPUTS_OBSERVED', False),
    ('PROTECTION_INPUTS_UNAVAILABLE', False),
    ('PROTECTION_EVALUATED', False),
    ('OVERNIGHT_REVIEWED', False),
    ('GUARDIAN_WRITER_CHANGED', True),
    ('PROTECTION_EXIT_TRIGGERED', True),
    ('PROTECTION_CLOSED', True),
])
async def test_observations_update_current_protection_without_writing_an_outbox_snapshot(kind, journaled):
    repository, _, original, _, _ = fixture()
    repository.exposure._event = AsyncMock()
    session = N(execute=AsyncMock())

    saved = await repository._save(session, original, kind)

    assert saved == original
    assert 'UPDATE option_protection_session' in session.execute.await_args.args[0]
    if journaled:
        repository.exposure._event.assert_awaited_once()
        assert repository.exposure._event.await_args.args[3] == kind
    else:
        repository.exposure._event.assert_not_awaited()


@pytest.mark.asyncio
async def test_identical_evaluation_is_skipped_but_a_real_exit_trigger_is_journaled(monkeypatch):
    repository, _, original, target, now = fixture()
    current = original.model_copy(update={'reservation_id': 'reservation'})
    session = N()

    @asynccontextmanager
    async def sessions():
        yield session

    async def save(_, details, kind):
        nonlocal current
        current = details
        return details

    repository.sessions = sessions
    repository.exposure._lock = AsyncMock(return_value={'global_halt': False})
    repository._read = AsyncMock(side_effect=lambda *args: current)
    repository._now = AsyncMock(side_effect=[now, now, now + timedelta(seconds=1), now + timedelta(seconds=1),
        now + timedelta(seconds=2), now + timedelta(seconds=2)])
    repository._save = AsyncMock(side_effect=save)
    exit_state = N(effective_stop=Decimal('1'), highwater=None, trailing_active=False,
        leg_stops={}, leg_targets={}, underlying_stop=None, profit_target_trail=None)
    decision = N(action='HOLD', reason=None, state=exit_state)
    monkeypatch.setattr('src.risk_service.options_protection.evaluate_protection',
        lambda *args, **kwargs: (decision, '1', None, []))

    initial = await repository.evaluate('session', target, owner='guardian', epoch=1)
    repeated = await repository.evaluate('session', target, owner='guardian', epoch=1)
    assert repeated is initial
    repository._save.assert_awaited_once_with(session, initial, 'PROTECTION_EVALUATED')

    decision.action, decision.reason = 'CLOSE', 'STOP'
    triggered = await repository.evaluate('session', target, owner='guardian', epoch=1)
    assert triggered.active_close_intent_id and triggered.close_reason == 'STOP'
    assert triggered.session.resource_version == initial.session.resource_version + 1
    repository._save.assert_awaited_with(session, triggered, 'PROTECTION_EXIT_TRIGGERED')


@pytest.mark.integration
@pytest.mark.asyncio
async def test_existing_open_holding_revises_deadline_without_rewriting_its_opening(monkeypatch):
    from pathlib import Path

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from ati_shared_sdk.common.options.canonical import utc_datetime
    from ati_shared_sdk.common.options.protection import ProtectionHoldingRevision, ProtectionOrdersEvidence, evaluate_protection
    from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
    from src.risk_service.routes.options_protection import router
    from tests.risk_service.test_exposure_repository_mariadb import database

    async with database() as (exposure, scope, clock, sessions):
        root = Path(__file__).resolve().parents[2]
        sql = (root / 'data/algo_trader.sql').read_text()
        block = sql.split('-- ATI_OPTIONS_V9_PROTECTION_BEGIN')[1].split('-- ATI_OPTIONS_V9_PROTECTION_END')[0]
        async with sessions() as session:
            for statement in '\n'.join(line for line in block.splitlines() if not line.lstrip().startswith('--')).split(';'):
                if statement.strip():
                    await session.execute(statement)
        target = ExecutionTarget(**scope.model_dump(),profile_id='fixture',expected_generation=1)
        spec, command = inputs(target)
        group = command.order_group.model_copy(update={'status':'FILLED'})
        state = dict(protection_session_id=group.protection_session_id,round_id=group.round_id,
            plan_hash=group.plan_hash,execution_target=target.model_dump(mode='json'),status='ARMED',
            actual_legs=[dict(leg_id=leg.leg_id,signed_contracts=leg.ratio*group.groups) for leg in spec.legs],
            effective_stop_value=spec.exit_policy.initial_stop_value, highwater_value='2',guardian_owner='fixture',
            guardian_epoch=1,lease_expires_at=None,active_close_group_id=None,orders_checkpoint='orders',
            account_checkpoint='account',resource_version=1)
        owned = [dict(lot_id='lot-'+leg.leg_id,basket_id=group.basket_id,round_id=group.round_id,
            contract_id=leg.contract.contract_id,signed_remaining_contracts=leg.ratio*group.groups,source_ref='native-fixture')
            for leg in spec.legs]
        envelope = dict(query=dict(context=target.model_dump(mode='json'),protection_session_id=group.protection_session_id,
            basket_id=group.basket_id,round_id=group.round_id,plan_hash=group.plan_hash),
            ownership=dict(execution_target=target.model_dump(mode='json'),checkpoint='orders',as_of=utc_string(clock[0]),
            complete=True,lots=owned,allocated_lifecycle_refs=[],owned_order_refs=[],unresolved_order_refs=[]),
            financial_sequence=1,raw_sequence=1,groups=[dict(order_group=group.model_dump(mode='json'),
            resource_version=2,active_close=False,progress_reasons=[])],
            lots=[dict(lot_id=lot['lot_id'],leg_id=leg.leg_id,contract_id=lot['contract_id'],
            signed_remaining_contracts=lot['signed_remaining_contracts'],reserved_close_contracts=0)
            for leg,lot in zip(spec.legs,owned)])
        evidence=ProtectionOrdersEvidence.model_validate({**envelope,'checkpoint':digest(envelope)})
        details=ProtectionDetails(session=ProtectionSession.model_validate(state), spec=spec, reservation_id=None,
            health_reasons=[],active_close_intent_id=None,close_reason=None,requested_groups=None,orders_evidence=evidence)
        repository=OptionProtectionRepository(exposure)
        monkeypatch.setattr(repository,'_now',AsyncMock(side_effect=lambda _:clock[0]))
        native_due=min(leg.contract.expiry for leg in spec.legs)+'T19:30:00Z'
        async def calendar(query):
            return N(query=query,due_at=native_due,reason_codes=[],expires_at=utc_string(clock[0]+timedelta(seconds=10)),
                calendar=dict(observed_at=utc_string(clock[0]),sessions=[{'session_open_at':query.trade_date+'T13:30:00Z'}]))
        read=AsyncMock(side_effect=calendar)
        try:
            async with sessions() as session:
                await repository._save(session,details,'TEST_OPENING',create=True)
            request=ProtectionHoldingRevision(context=target,command_id='switch-holding',expected_version=1,
                mode='MULTI_DAY',expected_due_at=spec.exit_policy.due_at)
            app = FastAPI()
            app.include_router(router)
            token = 'synthetic-options-credential-only-for-acceptance'
            app.state.options_service_auth = OptionServiceAuth({'options': token})
            app.state.option_protection_repository = repository
            app.state.option_guardian = N(market=N(calendar=read))
            route = f'/internal/options/v1/protection-sessions/{group.protection_session_id}/holding-revision'
            async with AsyncClient(transport=ASGITransport(app=app),base_url='http://risk-test',
                    headers={'Authorization':f'Bearer {token}'}) as client:
                payload = request.model_dump(mode='json')
                response = await client.post(route,json=payload)
                assert response.status_code == 200, response.text
                revised = ProtectionDetails.model_validate(response.json())
                replay = await client.post(route,json=payload)
                assert replay.status_code == 200 and replay.json() == response.json()
            assert revised.spec==details.spec and revised.session.plan_hash==details.session.plan_hash
            assert revised.session.actual_legs==details.session.actual_legs
            assert revised.session.highwater_value==details.session.highwater_value
            assert revised.effective_due_at==native_due and revised.exit_policy_override.overnight=='HOLD_TO_DEADLINE'
            assert utc_datetime(revised.effective_due_at)>utc_datetime(details.spec.exit_policy.due_at)
            old_due=utc_datetime(details.spec.exit_policy.due_at)
            assert evaluate_protection(details,None,now=old_due)[0].reason=='DUE_AT'
            assert evaluate_protection(revised,None,now=old_due)[0].reason!='DUE_AT'
            assert evaluate_protection(revised,None,now=utc_datetime(native_due))[0].reason=='DUE_AT'
            read.assert_awaited_once()
            with pytest.raises(OptionDomainError,match='VERSION_CONFLICT'):
                await repository.revise_holding(group.protection_session_id,request.model_copy(update={'command_id':'stale'}),read)
            assert await repository.get(group.protection_session_id,target)==revised
        finally:
            async with sessions() as session:
                await session.execute('DELETE FROM option_protection_session WHERE account_key=:key',dict(key=scope.key))
                await session.execute('DELETE FROM option_protection_command WHERE account_key=:key',dict(key=scope.key))
