"""Synthetic native responses; the provider has no broker send port."""
from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import BrokerOptionBinding, NativeOptionCostObservation, OrderPreview, option_request_hash
from algo_trader_broker_sdk.options_calendar import OptionCalendar, OptionCalendarSource, OptionTradingSession
from ati_shared_sdk.common.options.canonical import digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarEvidence, calendar_deadlines
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.semantics import structure_family
from src.risk_service.options_entry_policies import OptionEntryPolicies, OptionEntryPolicyRule
from src.risk_service.paper_entry_policy import PaperNativeEntryPolicies

NOW = utc_datetime('2026-10-28T15:00:00Z')


def spec():
    raw = json.loads((Path(__file__).parents[1] / 'orders/fixtures/options-journal.json').read_text())['spec']
    raw = deepcopy(raw)
    target = dict(broker='IBKR', environment='PAPER', account_id='synthetic-paper', profile_id='fixture-profile', expected_generation=52)
    raw['execution_target'] = target
    for i, (leg, binding) in enumerate(zip(raw['legs'], raw['bindings'])):
        leg['ratio'] = 1
        leg['contract'].update(underlying='QQQ', expiry='2026-10-30', right='P' if i == 0 else 'C', strike='721' if i == 0 else '723')
        leg['contract']['contract_id'] = 'opt_' + content_hash('CanonicalContract', leg['contract'])
        binding.update(contract_id=leg['contract']['contract_id'], broker='IBKR', environment='PAPER', profile_id=target['profile_id'],
            generation=52, provider_contract_id=str(1001+i), local_symbol='SYNTHETIC_'+str(i), exchange='SMART',
            qualified_at=utc_string(NOW-timedelta(seconds=1)), metadata_hash=digest(leg['contract']))
    raw['groups'] = 1
    raw['entry_policy'].update(trade_date='2026-10-28', valid_from='2026-10-28T14:00:00Z', entry_deadline='2026-10-28T19:30:00Z')
    raw['order_policy'].update(entry_signed_limit='0.91', max_adverse_slippage='0.02', max_attempts=3)
    raw['risk_policy'].update(max_loss_cash='500', max_bp_claim='90000', assignment_cash_bound='90000', max_contracts=2)
    raw['exit_policy'].update(initial_stop_value='0.45', take_profit_value='1.46', due_at='2026-10-28T19:45:00Z', overnight='DENY', rule=None)
    raw['confirmation'].update(confirmed_at=utc_string(NOW), quote_as_of=utc_string(NOW))
    return OptionExecutionSpec.model_validate(raw)


def fixture(*, maximum='1.3', close_error=None, plan_override=None, assessment_phase='PLAN_REVIEW',
            margin=None, estimate='1'):
    plan = plan_override or spec()
    request = OptionEntryRequest(context=plan.execution_target, spec=plan, command_id='synthetic-command', round_id='synthetic-round',
        order_group_id='synthetic-group', intent_id='synthetic-intent', assessment_phase=assessment_phase)
    now = [NOW]
    async def calendar(query):
        current = now[0]
        native = OptionCalendar(scope=market_scope(request.context), trade_date=query.trade_date, timezone='America/New_York',
            observed_at=utc_string(current), expires_at=utc_string(current+timedelta(minutes=5)), revision='synthetic',
            sources=(OptionCalendarSource('https://example.invalid/synthetic', utc_string(current), '2026-10-28T00:00:00Z', '2026-10-29T00:00:00Z', 'fixture'),),
            sessions=tuple(OptionTradingSession(leg.contract.contract_id, query.trade_date, True, '2026-10-28T13:30:00Z',
                '2026-10-28T20:00:00Z', '2026-10-28T20:00:00Z', '2026-10-28T20:00:00Z', None, ()) for leg in plan.legs))
        due, entry, reasons = calendar_deadlines(query, native, 'IMPLEMENTED')
        wire = dict(query=query.model_dump(mode='json'), calendar=dataclass_to_payload(native), due_at=due, entry_deadline=entry,
            capability_status='IMPLEMENTED', expires_at=native.expires_at, reason_codes=reasons)
        return OptionMarketCalendarEvidence(**wire, evidence_hash=digest(wire))
    bindings = [BrokerOptionBinding('ibkr_paper', 'fixture', 'paper', request.context.account_id, b.contract_id,
        b.provider_contract_id, b.local_symbol, b.exchange, b.qualified_at, b.metadata_hash) for b in plan.bindings]
    qualified = N(results=[N(canonical_id=b.canonical_id, status='EXACT', binding=b, contract=leg.contract) for b, leg in zip(bindings, plan.legs)])
    market = N(calendar=AsyncMock(side_effect=calendar), resolve=AsyncMock(return_value=qualified),
        capabilities=AsyncMock(return_value=N(scope=market_scope(request.context), observed_at=utc_string(NOW),
            expires_at=utc_string(NOW+timedelta(minutes=5)), revision='fixture', shapes=[N(structure=structure_family([leg.model_dump(mode='json') for leg in plan.legs]), route='NATIVE',
                capability=N(status='IMPLEMENTED'), net_tick='0.01', max_legs=len(plan.legs), max_ratio=2, native_combo=True)])))
    async def preview(native):
        assert native.authorization_ref == 'BROKER_PREVIEW_NO_EXECUTION_AUTHORITY'
        if native.legs[0].position_effect == 'CLOSE' and close_error:
            raise close_error
        costs = NativeOptionCostObservation.from_native(scope=market_scope(request.context), request_hash=option_request_hash(native),
            observed_at=utc_string(now[0]), api_version='178', native_fields=dict(commission=estimate, minCommission='0.8' if estimate else None,
                maxCommission=maximum, commissionCurrency='USD'))
        return OrderPreview('BROKER_WHAT_IF', margin, costs.estimate_cash, 'USD', (), utc_string(now[0]), costs)
    runner = N(admission_fence=AsyncMock(), preview_option_order=AsyncMock(side_effect=preview))
    guardian = N(market=market, admission_activation=N(runner=runner))
    provider = PaperNativeEntryPolicies(guardian, clock=lambda: now[0])
    return request, provider, guardian, now


@pytest.mark.asyncio
async def test_real_provider_reuses_exact_immutable_model_without_repeating_what_if():
    request, provider, guardian, now = fixture()
    policy = await provider.policy(request)
    assert policy.method == 'PAPER_MODEL_ESTIMATE' and policy.certification is None
    assert policy.required_cash_bound == '100.8' and policy.assignment_cash_requirement == '0'
    calls = guardian.admission_activation.runner.preview_option_order.await_args_list
    assert len(calls) == 2
    assert [(c.args[0].signed_limit, [(leg.side, leg.position_effect) for leg in c.args[0].legs]) for c in calls] == [
        ('0.93', [('BUY', 'OPEN'), ('BUY', 'OPEN')]), ('-0.45', [('SELL', 'CLOSE'), ('SELL', 'CLOSE')])]
    now[0] += timedelta(seconds=1)
    assert await provider.policy(request) == policy
    await provider.validate_current(request, policy)
    assert len(guardian.admission_activation.runner.preview_option_order.await_args_list) == 2
    # A restarted Risk validates retained proof, not a replacement observation.
    restarted = PaperNativeEntryPolicies(guardian, clock=lambda: now[0])
    await restarted.validate_current(request, policy)
    assert guardian.admission_activation.runner.preview_option_order.await_count == 2
    assert all(c.kwargs == {'enforce': False} for c in guardian.admission_activation.runner.admission_fence.await_args_list)


@pytest.mark.asyncio
async def test_native_prices_and_reserves_preserve_supported_decimal_precision():
    request, provider, guardian, _ = fixture()
    raw = request.spec.model_dump(mode='json')
    raw['order_policy'].update(entry_signed_limit='12345678901234567.123456789012',
        max_adverse_slippage='0.000000000001')
    raw['exit_policy'].update(initial_stop_value='12345678901234566.123456789012',
        take_profit_value='12345678901234568.123456789012')
    plan = OptionExecutionSpec.model_validate(raw)
    request = request.model_copy(update=dict(spec=plan))
    policy = await provider.policy(request)
    calls = guardian.admission_activation.runner.preview_option_order.await_args_list
    assert [call.args[0].signed_limit for call in calls] == [
        '12345678901234567.123456789013', '-12345678901234566.123456789012']
    assert policy.required_cash_bound == '1234567890123456720.1456789013'


@pytest.mark.asyncio
async def test_claim_rejects_expiry_and_plan_change_without_recollecting():
    request, provider, guardian, now = fixture()
    policy = await provider.policy(request)
    changed = request.model_copy(update=dict(spec=request.spec.model_copy(update=dict(groups=2))))
    with pytest.raises(OptionDomainError, match='EXPOSURE_POLICY_CHANGED'):
        await provider.validate_current(changed, policy)
    now[0] += timedelta(seconds=30)
    with pytest.raises(OptionDomainError, match='EXPOSURE_ESTIMATE_EXPIRED'):
        await provider.validate_current(request, policy)
    assert guardian.admission_activation.runner.preview_option_order.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('maximum', [None, '-1', '1.7976931348623157e308'])
async def test_unknown_fee_maximum_never_becomes_zero_or_point_estimate(maximum):
    request, provider, _, _ = fixture(maximum=maximum)
    with pytest.raises(OptionDomainError, match='PAPER_MODEL_NATIVE_FEE_MAX_UNAVAILABLE'):
        await provider.policy(request)
    assert not provider._cache


@pytest.mark.asyncio
async def test_native_close_rejection_is_not_hidden_by_a_local_fee_guess():
    request, provider, guardian, _ = fixture(close_error=OptionDomainError('NATIVE_CLOSE_PREVIEW_UNSUPPORTED', 'Synthetic native rejection.'))
    with pytest.raises(OptionDomainError, match='NATIVE_CLOSE_PREVIEW_UNSUPPORTED'):
        await provider.policy(request)
    assert not provider._cache and guardian.admission_activation.runner.preview_option_order.await_count == 2


@pytest.mark.asyncio
async def test_live_is_rejected_before_native_read():
    request, provider, guardian, _ = fixture()
    plan = request.spec.model_copy(update=dict(execution_target=request.context.model_copy(update=dict(environment='LIVE')),
        bindings=[binding.model_copy(update=dict(environment='LIVE')) for binding in request.spec.bindings]))
    request = request.model_copy(update=dict(context=plan.execution_target, spec=plan))
    with pytest.raises(OptionDomainError, match='PAPER_MODEL_SCOPE_UNSUPPORTED'):
        await provider.policy(request)
    guardian.market.calendar.assert_not_awaited()
    guardian.admission_activation.runner.admission_fence.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('spread', [False, True])
async def test_premarket_zero_dte_review_uses_exact_native_costs_without_entry_authority(monkeypatch, spread):
    monkeypatch.setattr(__import__(__name__, fromlist=['NOW']), 'NOW', utc_datetime('2026-10-28T11:00:00Z'))
    raw = spec().model_dump(mode='json')
    for i, (leg, binding) in enumerate(zip(raw['legs'], raw['bindings'])):
        leg['contract'].update(expiry='2026-10-28', **({'right':'C'} if spread else {}))
        leg['contract']['contract_id'] = 'opt_' + content_hash('CanonicalContract', leg['contract'])
        binding['contract_id'] = leg['contract']['contract_id']
        binding['metadata_hash'] = digest(leg['contract'])
        if spread and i == 1:
            leg['ratio'] = -1
    plan = OptionExecutionSpec.model_validate(raw)
    request, provider, guardian, now = fixture(plan_override=plan, margin='200')
    policy = await provider.policy(request)
    assert policy.method == 'BROKER_WHAT_IF' and policy.certification is None
    assert policy.source_ref.startswith('native-review-')
    # Native review budgets the reported maximum, while retaining the point
    # estimate separately in its source preview.
    assert policy.opening_fee_cash == policy.closing_fee_cash == '1.3'
    assert policy.required_buying_power_bound == '200'
    assert guardian.admission_activation.runner.preview_option_order.await_count == 2
    assert all(c.kwargs == {'enforce': False} for c in guardian.admission_activation.runner.admission_fence.await_args_list)
    await provider.validate_current(request, policy)
    with pytest.raises(OptionDomainError, match='PLAN_PREPARATION_SCOPE_INVALID'):
        await provider.validate_current(request.model_copy(update={'assessment_phase': 'ENTRY'}), policy)
    with pytest.raises(OptionDomainError, match='NATIVE_ENTRY_CALENDAR_INVALID'):
        await provider.policy(request.model_copy(update={'assessment_phase': 'ENTRY'}))
    assert guardian.admission_activation.runner.preview_option_order.await_count == 2
    now[0] += timedelta(seconds=6)
    with pytest.raises(OptionDomainError, match='EXPOSURE_ESTIMATE_EXPIRED'):
        await provider.validate_current(request, policy)


@pytest.mark.asyncio
async def test_explicit_account_policy_never_falls_back_outside_its_coverage():
    request, provider, guardian, _ = fixture()
    registry = OptionEntryPolicies(fallback=provider)
    policy = await registry.policy(request)
    await registry.validate_current(request, policy)
    rule = OptionEntryPolicyRule(account=dict(broker='IBKR', environment='PAPER', account_id=request.context.account_id),
        policy_id='explicit', revision=1, source_ref='fixture', underlying='SPY', structure='LONG_CALL',
        expiry_from='2026-10-01', expiry_through='2026-10-02', strike_min='1', strike_max='2', max_groups=1,
        max_attempts=1, max_abs_entry_price='1', required_cash_per_group='1', required_buying_power_per_group='1',
        incremental_risk_cash_per_group='1', assignment_cash_per_group='0', opening_fee_fixed_cash='1',
        opening_fee_per_contract='1', closing_fee_fixed_cash='1', closing_fee_per_contract='1',
        as_of='2026-10-01T00:00:00Z', expires_at='2026-10-02T00:00:00Z')
    registry.rules = (rule,)
    with pytest.raises(OptionDomainError, match='EXPOSURE_POLICY_UNAVAILABLE'):
        await registry.policy(request)
    with pytest.raises(OptionDomainError, match='EXPOSURE_POLICY_CHANGED'):
        await registry.validate_current(request, policy)
    assert guardian.admission_activation.runner.preview_option_order.await_count == 2
