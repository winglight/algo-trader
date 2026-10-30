"""Caller execution constraints survive account-independent economic plans."""
from copy import deepcopy
from types import MethodType, SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import pytest

from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import StartBasket
from ati_shared_sdk.common.options.canonical import digest, strict_json_loads
from src.options_service.plan_binding import bind_execution_plan, plan_hash
from src.options_service.repository import LocalOptionsRepository, wire
from src.options_service.service import LocalOptionsService
from tests.options.test_account_independent_plans import environment


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['start', 'approve_daily'])
@pytest.mark.parametrize('field,value', [
    ('environment', 'PAPER'), ('environment', 'LIVE'),
    ('account_id', 'another-account'), ('profile_id', 'another-profile'),
    ('broker', 'another-broker'), ('expected_generation', 92),
])
async def test_explicit_start_target_mismatch_rejected_before_qualification_or_writes(field, value, operation):
    service, basket, neutral, session, target, market = environment()
    if field == 'environment':
        target = target.model_copy(update={'environment': 'LIVE' if value == 'PAPER' else 'PAPER'})
        service.guard.current.return_value = target
    expected = target.model_copy(update={field: value})
    service.repository.start = AsyncMock()
    service.grants = N(approve=AsyncMock())
    request = StartBasket(expected_version=4, plan_hash=plan_hash(neutral),
        trade_date='2026-10-05', execution_target=expected)
    with pytest.raises(OptionDomainError, match='EXECUTION_TARGET_CHANGED') as rejected:
        await getattr(LocalOptionsService, operation)(service, neutral.basket_id, request, 'owner', 'explicit-target')
    from ati_shared_sdk.common.options.http_errors import option_error_response
    response = await option_error_response(N(state=N()), rejected.value)
    assert response.status_code == 409
    service.grants.approve.assert_not_awaited()
    service.repository.start.assert_not_awaited()
    market.resolve.assert_not_awaited()
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('explicit', [False, True])
async def test_start_same_target_or_omitted_persists_native_round_and_preserves_plan(explicit):
    service, basket, neutral, session, target, _ = environment()
    frozen = deepcopy(basket['plan'])
    service.repository.start = MethodType(LocalOptionsRepository.start, service.repository)
    async def rows(_session, sql, values):
        if 'FROM option_local_plan' in sql:
            return dict(payload=wire(frozen), payload_hash=digest(frozen), reference_snapshot=None, reference_snapshot_hash=None)
        if 'COUNT(*)' in sql:
            return dict(attempts=0, daily_attempts=0, total=0, daily=0)
        if 'active_basket_id' in sql:
            return None
        raise AssertionError(sql)
    request = StartBasket(expected_version=4, plan_hash=plan_hash(neutral), trade_date='2026-10-05',
        **({'execution_target': target} if explicit else {}))
    with patch('src.options_service.repository.row', rows), patch('src.options_service.grants.DailyGrantRepository.revoke_available', AsyncMock()):
        result = await LocalOptionsService.start(service, neutral.basket_id, request, 'owner', 'same-target')
    assert result['state'] == 'PREPARING'
    payload = strict_json_loads(session.execute.await_args_list[0].args[1]['payload'])
    assert payload['entry_request']['context'] == target.model_dump(mode='json')
    assert payload['grant']['execution_target'] == target.model_dump(mode='json')
    assert basket['plan'] == frozen
    assert payload['source_plan']['plan_hash'] == request.plan_hash


@pytest.mark.asyncio
async def test_repository_rechecks_explicit_target_before_round_or_grant_mutations():
    service, basket, neutral, session, target, _ = environment()
    execution = await bind_execution_plan(service, neutral)
    request = StartBasket(expected_version=4, plan_hash=plan_hash(neutral), trade_date='2026-10-05',
        execution_target=target.model_copy(update={'environment': 'LIVE' if target.environment == 'PAPER' else 'PAPER'}))
    saved = dict(payload=wire(basket['plan']), payload_hash=digest(basket['plan']))
    with patch('src.options_service.repository.row', AsyncMock(return_value=saved)), patch(
            'src.options_service.grants.DailyGrantRepository.revoke_available', AsyncMock()) as revoke:
        with pytest.raises(OptionDomainError, match='EXECUTION_TARGET_CHANGED'):
            await LocalOptionsRepository.start(service.repository, neutral.basket_id, request, 'owner', 'repo-target', execution_spec=execution)
    revoke.assert_not_awaited()
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_target_idempotent_receipt_recovered_without_rebinding():
    service, _, neutral, session, target, market = environment()
    prior = dict(round_id='original-round', state='PREPARING', resource_version=5)
    service.repository.previous.return_value = prior
    service.guard.current.side_effect = AssertionError('Receipt replay must not rebind')
    request = StartBasket(expected_version=4, plan_hash=plan_hash(neutral), trade_date='2026-10-05', execution_target=target)
    assert await LocalOptionsService.start(service, neutral.basket_id, request, 'owner', 'same-key') == prior
    service.guard.current.assert_not_awaited()
    market.resolve.assert_not_awaited()
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_binding_keeps_native_guard_after_contract_qualification():
    service, _, neutral, session, target, market = environment()
    service.repository.start = AsyncMock()
    service.guard.guard.side_effect = [None, None, None, OptionDomainError('EXECUTION_TARGET_CHANGED', 'Synthetic reconnect')]
    request = StartBasket(expected_version=4, plan_hash=plan_hash(neutral), trade_date='2026-10-05', execution_target=target)
    with pytest.raises(OptionDomainError, match='EXECUTION_TARGET_CHANGED'):
        await LocalOptionsService.start(service, neutral.basket_id, request, 'owner', 'reconnect')
    assert market.resolve.await_count == 1
    assert service.guard.guard.await_count == 4
    service.guard.guard.assert_awaited_with(target)
    service.repository.start.assert_not_awaited()
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('explicit', [False, True])
async def test_daily_approval_same_target_or_omitted_keeps_existing_binding_behavior(explicit):
    service, basket, neutral, session, target, _ = environment()
    frozen = deepcopy(basket['plan'])
    service.grants = N(approve=AsyncMock(return_value={'synthetic': 'accepted'}))
    request = StartBasket(expected_version=4, plan_hash=plan_hash(neutral), trade_date='2026-10-05',
        **({'execution_target': target} if explicit else {}))
    assert await LocalOptionsService.approve_daily(service, neutral.basket_id, request, 'owner', 'daily-target') == {'synthetic': 'accepted'}
    assert service.grants.approve.await_args.kwargs['execution_spec'].execution_target == target
    assert basket['plan'] == frozen
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_daily_repository_rechecks_target_before_day_gate_or_grant_mutations():
    from src.options_service.grants import DailyGrantRepository
    service, basket, neutral, session, target, _ = environment()
    execution = await bind_execution_plan(service, neutral)
    request = StartBasket(expected_version=4, plan_hash=plan_hash(neutral), trade_date='2026-10-05',
        execution_target=target.model_copy(update={'environment': 'LIVE' if target.environment == 'PAPER' else 'PAPER'}))
    saved = dict(payload=wire(basket['plan']), payload_hash=digest(basket['plan']))
    grants = DailyGrantRepository(service.repository)
    grants.day = AsyncMock()
    with patch('src.options_service.grants.row', AsyncMock(return_value=saved)):
        with pytest.raises(OptionDomainError, match='EXECUTION_TARGET_CHANGED'):
            await grants.approve(neutral.basket_id, request, 'owner', 'daily-repo-target', execution_spec=execution)
    grants.day.assert_not_awaited()
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_daily_explicit_target_receipt_replay_does_not_rebind_or_regrant():
    service, _, neutral, session, target, market = environment()
    prior = {'synthetic': 'retained-daily-receipt'}
    service.repository.previous.return_value = prior
    service.guard.current.side_effect = AssertionError('Receipt replay must not rebind')
    service.grants = N(approve=AsyncMock())
    request = StartBasket(expected_version=4, plan_hash=plan_hash(neutral), trade_date='2026-10-05', execution_target=target)
    assert await LocalOptionsService.approve_daily(service, neutral.basket_id, request, 'owner', 'same-daily-key') == prior
    service.guard.current.assert_not_awaited()
    service.grants.approve.assert_not_awaited()
    market.resolve.assert_not_awaited()
    session.execute.assert_not_awaited()
