"""Economic plans survive reconnects; only a new round binds broker evidence."""
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import MethodType, SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.options.canonical import digest, strict_json_loads, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.models import ExecutionTarget, LegacyPlanVersion, OptionExecutionSpec, OptionPlanSpec, StartBasket
from ati_shared_sdk.common.options.plan_profiles import profile_pin
from src.options_service.plan_binding import bind_execution_plan, plan_hash, plan_spec, read_plan_version
from src.options_service.preferences import PlanPreferences, save_preferences
from src.options_service.proposals import LocalProposalService
from src.options_service.repository import LocalOptionsRepository, wire
from src.options_service.service import LocalOptionsService
from tests.options.test_workspace_estimate_proof import saved


NOW = datetime(2026, 10, 5, 14, 1, tzinfo=timezone.utc)


def execution_spec():
    raw = saved().spec.model_dump(mode='json')
    raw.update(plan_profile='T09', template_pins=[profile_pin('T09')])
    raw['confirmation']['confirmed_by'] = 'owner'
    return OptionExecutionSpec.model_validate(raw)


def plan_version(spec, *, legacy=False):
    raw = dict(plan_id='plan-saved', basket_id=spec.basket_id, version=spec.plan_version,
        resource_version=4, status='CONFIRMED', content_hash='0' * 64,
        spec=spec.model_dump(mode='json'))
    raw['content_hash'] = content_hash('LegacyPlanVersion' if legacy else 'PlanVersion', raw)
    return raw


def environment():
    original = execution_spec()
    neutral = plan_spec(original)
    plan = plan_version(neutral)
    basket = dict(basket_id=neutral.basket_id, resource_version=4, plan_version=neutral.plan_version,
        current_plan_id=plan['plan_id'], status='READY', plan=plan, draft=None,
        execution_target=original.execution_target.model_dump(mode='json'),
        origin=dict(selection=dict(content_hash=neutral.selection_hash,
            legs=[leg.model_dump(mode='json') for leg in neutral.legs])))
    session = N(execute=AsyncMock())

    @asynccontextmanager
    async def sessions():
        yield session

    repo = N(sessions=sessions, basket=AsyncMock(return_value=basket),
        read=AsyncMock(return_value=basket), previous=AsyncMock(return_value=None),
        version=LocalOptionsRepository.version, receipt=AsyncMock(), now=AsyncMock(return_value=NOW))
    current = original.execution_target.model_copy(update=dict(account_id='current-account',
        profile_id='current-profile', expected_generation=91))
    guard = N(current=AsyncMock(return_value=current), guard=AsyncMock())

    async def resolve(target, query):
        assert target == guard.current.return_value
        return N(results=[N(canonical_id=contract.canonical_id, status='EXACT', contract=contract,
            binding=N(canonical_id=contract.canonical_id, broker_contract_id='current-native-' + str(i),
                local_symbol='current-symbol-' + str(i), exchange='SMART', adapter_id='native',
                adapter_version='2', qualified_at=utc_string(NOW)))
            for i, contract in enumerate(query.contracts)])

    capabilities = N(adapter_id='native', adapter_version='2', observed_at=utc_string(NOW),
        expires_at=utc_string(NOW + timedelta(seconds=30)), shapes=[N(structure='LONG_CALL',
            max_legs=1, native_combo=False, capability=N(status='IMPLEMENTED'), net_tick='0.01')])
    async def native_bind(spec):
        active = guard.current.return_value
        bindings = [binding.model_copy(update=dict(broker=active.broker, environment=active.environment,
            profile_id=active.profile_id, generation=active.expected_generation,
            provider_contract_id='current-native-'+str(i))) for i,binding in enumerate(original.bindings)]
        return OptionExecutionSpec.model_validate({**spec.model_dump(mode='json'), 'protocol':'option-execution/1.0',
            'execution_target':active.model_dump(mode='json'), 'bindings':[b.model_dump(mode='json') for b in bindings]})
    guard.bind_plan = AsyncMock(side_effect=native_bind)
    market = N(resolve=AsyncMock(side_effect=resolve), capabilities=AsyncMock(return_value=capabilities),
        snapshot=AsyncMock(side_effect=AssertionError('Saving must not request live quotes')))
    service = N(repository=repo, guard=guard, new_entry_enabled=True)
    service.check_plan_source = MethodType(LocalOptionsService.check_plan_source, service)
    service.proposals = LocalProposalService(service, market=market, feed='provider_native')
    return service, basket, neutral, session, current, market


def test_verified_legacy_projection_preserves_economics_across_account_and_generation_changes():
    original = execution_spec()
    old = plan_version(original, legacy=True)
    assert LegacyPlanVersion.model_validate(old)
    untouched = deepcopy(old)
    other = deepcopy(old)
    other['spec']['execution_target'].update(account_id='another-account', expected_generation=102)
    for binding in other['spec']['bindings']:
        binding['generation'] = 102
        binding['provider_contract_id'] = 'new-' + binding['provider_contract_id']
    other['content_hash'] = content_hash('LegacyPlanVersion', other)
    projected = read_plan_version(old)
    reconnected = read_plan_version(other)
    assert projected.spec == reconnected.spec
    assert projected.content_hash == reconnected.content_hash
    assert plan_hash(old['spec']) == plan_hash(other['spec'])
    assert old == untouched, 'Legacy reads must not rewrite financial evidence'
    assert 'execution_target' not in projected.spec.model_dump(mode='json')
    assert 'bindings' not in projected.spec.model_dump(mode='json')


def test_corrupt_legacy_plan_is_rejected_before_projection():
    raw = plan_version(execution_spec(), legacy=True)
    raw['spec']['groups'] += 1
    with pytest.raises((ValidationError, ValueError)):
        read_plan_version(raw)
    raw = plan_version(execution_spec(), legacy=True)
    raw['content_hash'] = '0' * 64
    with pytest.raises((ValidationError, ValueError)):
        read_plan_version(raw)


@pytest.mark.asyncio
async def test_binding_current_connections_changes_only_execution_and_not_plan_identity():
    service, basket, neutral, _, target, market = environment()
    frozen = deepcopy(basket['plan'])
    identity = plan_hash(neutral)
    first = await bind_execution_plan(service, neutral)
    assert first.execution_target == target
    assert [binding.provider_contract_id for binding in first.bindings] == ['current-native-0', 'current-native-1']
    service.guard.current.return_value = target.model_copy(update=dict(account_id='second-account', expected_generation=92))
    second = await bind_execution_plan(service, neutral)
    assert second.execution_target.account_id == 'second-account'
    assert all(binding.generation == 92 for binding in second.bindings)
    assert plan_spec(first) == plan_spec(second) == neutral
    assert plan_hash(first) == plan_hash(second) == identity
    assert basket['plan'] == frozen
    assert service.guard.bind_plan.await_count == 2
    market.resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_binds_current_spec_into_round_without_rewriting_saved_plan():
    service, basket, neutral, session, target, _ = environment()
    frozen = deepcopy(basket['plan'])
    stored = dict(payload=wire(frozen), payload_hash=digest(frozen),
        reference_snapshot=None, reference_snapshot_hash=None)
    service.repository.start = MethodType(LocalOptionsRepository.start, service.repository)

    async def rows(_session, sql, values):
        if 'FROM option_local_plan' in sql:
            return stored
        if 'COUNT(*)' in sql:
            return dict(attempts=0, daily_attempts=0, total=0, daily=0)
        if 'active_basket_id' in sql:
            return None
        raise AssertionError(sql)

    request = StartBasket(expected_version=4, plan_hash=plan_hash(neutral), trade_date='2026-10-05')
    with patch('src.options_service.repository.row', rows), patch(
            'src.options_service.grants.DailyGrantRepository.revoke_available', AsyncMock()):
        result = await LocalOptionsService.start(service, neutral.basket_id, request, 'owner', 'start-current')
    assert result['state'] == 'PREPARING'
    writes = session.execute.await_args_list
    assert len(writes) == 2
    assert 'INSERT INTO option_local_round' in writes[0].args[0]
    assert 'UPDATE option_local_basket' in writes[1].args[0]
    assert not any('INSERT INTO option_local_plan' in call.args[0] or 'UPDATE option_local_plan' in call.args[0] for call in writes)
    round_payload = strict_json_loads(writes[0].args[1]['payload'])
    assert round_payload['entry_request']['context'] == target.model_dump(mode='json')
    assert round_payload['entry_request']['spec']['execution_target'] == target.model_dump(mode='json')
    assert round_payload['source_plan']['plan_hash'] == request.plan_hash
    assert round_payload['source_plan']['plan_id'] == frozen['plan_id']
    assert plan_spec(round_payload['entry_request']['spec']) == neutral
    assert basket['plan'] == frozen


@pytest.mark.asyncio
async def test_start_retry_restores_receipt_before_current_connection_or_version_checks():
    service, _, neutral, session, _, market = environment()
    prior = dict(round_id='already-created-round', state='PREPARING', resource_version=5)
    service.repository.previous.return_value = prior
    service.repository.read.side_effect = AssertionError('Retry must not reread changed plan')
    service.guard.current.side_effect = AssertionError('Broker transport may now be offline')
    request = StartBasket(expected_version=4, plan_hash=plan_hash(neutral), trade_date='2026-10-05')
    assert await LocalOptionsService.start(service, neutral.basket_id, request, 'owner', 'same-start-key') == prior
    service.guard.current.assert_not_awaited()
    service.guard.guard.assert_not_awaited()
    market.resolve.assert_not_awaited()
    session.execute.assert_not_awaited()


def preferences_request(neutral):
    refs = neutral.exit_policy.rule.leg_prices
    return PlanPreferences(expected_version=4, exit_profile='T09', groups=neutral.groups,
        entry_policy=neutral.entry_policy, order_policy=neutral.order_policy,
        risk_policy=neutral.risk_policy, exit_policy=neutral.exit_policy,
        valuation_scenario=neutral.valuation_scenario, adverse_buffer='0.03', total_fee_bound_cash='4',
        price_inputs=[dict(leg_id=ref.leg_id, selected_source='MANUAL', manual_price=ref.entry,
            override_reason='User-reviewed fixed economic premium') for ref in refs])


@pytest.mark.asyncio
async def test_save_preferences_publishes_neutral_plan_with_real_source_validation_and_no_broker_io():
    service, basket, neutral, session, _, market = environment()
    original = deepcopy(basket)
    service.guard.current.side_effect = AssertionError('A saved plan does not need a broker')
    service.guard.guard.side_effect = AssertionError('Saving cannot guard an execution connection')
    market.resolve.side_effect = AssertionError('Saving cannot qualify native contracts')
    with patch('src.options_service.grants.DailyGrantRepository.revoke_available', AsyncMock()), patch(
            'src.options_service.saved_plans.row', AsyncMock(return_value=None)):
        result = await save_preferences(service, neutral.basket_id, preferences_request(neutral), 'owner', 'save-neutral', publish=True)
    assert result['saved']
    published = result['plan']['spec']
    assert published['protocol'] == 'option-plan/1.0'
    assert published['legs'] == original['origin']['selection']['legs']
    assert published['selection_hash'] == neutral.selection_hash
    assert published['plan_version'] == neutral.plan_version + 1
    assert 'execution_target' not in published and 'bindings' not in published
    service.guard.current.assert_not_awaited()
    service.guard.guard.assert_not_awaited()
    market.resolve.assert_not_awaited()
    market.capabilities.assert_not_awaited()
    market.snapshot.assert_not_awaited()
    assert basket == original
    statements = [call.args[0] for call in session.execute.await_args_list]
    assert any('INSERT INTO option_local_plan' in sql for sql in statements)
    assert not any('INSERT INTO option_local_round' in sql or 'UPDATE option_local_round' in sql for sql in statements)


@pytest.mark.asyncio
async def test_save_receipt_retry_succeeds_when_connection_and_current_plan_are_unavailable():
    service, _, neutral, session, _, market = environment()
    prior = dict(saved=True, resource_version=5, plan_id='already-saved-plan')
    service.repository.previous.return_value = prior
    service.repository.read.side_effect = AssertionError('Recover before current state reads')
    service.guard.current.side_effect = AssertionError('Current broker transport is offline')
    assert await save_preferences(service, neutral.basket_id, preferences_request(neutral),
        'owner', 'same-save-key', publish=True) == prior
    service.guard.current.assert_not_awaited()
    market.resolve.assert_not_awaited()
    session.execute.assert_not_awaited()
