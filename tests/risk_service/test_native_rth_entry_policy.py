"""RTH native funding is independent of the restricted paid-long reserve model."""
from copy import deepcopy
from datetime import timedelta

import pytest

from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from src.risk_service.options_entry_policies import OptionEntryPolicies
from tests.risk_service.test_paper_entry_provider import fixture, spec, NOW


def plan(family, *, expiry='2026-10-30'):
    raw = deepcopy(spec().model_dump(mode='json'))
    pattern = {'LONG_CALL': [(1, '721')], 'CALL_DEBIT_VERTICAL': [(1, '721'), (-1, '723')],
               'CALL_BUTTERFLY': [(1, '721'), (-2, '722'), (1, '723')]}[family]
    legs, bindings = [], []
    for index, (ratio, strike) in enumerate(pattern):
        leg = deepcopy(raw['legs'][0])
        leg.update(leg_id='leg-' + str(index), ratio=ratio)
        leg['contract'].update(right='C', strike=strike, expiry=expiry)
        leg['contract']['contract_id'] = 'opt_' + content_hash('CanonicalContract', leg['contract'])
        binding = deepcopy(raw['bindings'][0])
        binding.update(leg_id=leg['leg_id'], contract_id=leg['contract']['contract_id'],
            provider_contract_id=str(2000 + index), local_symbol='EXACT_' + str(index),
            metadata_hash=digest(leg['contract']))
        legs.append(leg)
        bindings.append(binding)
    raw.update(legs=legs, bindings=bindings)
    raw['risk_policy']['max_contracts'] = sum(abs(ratio) for ratio, _ in pattern)
    return OptionExecutionSpec.model_validate(raw)


@pytest.mark.asyncio
@pytest.mark.parametrize('family', ['LONG_CALL', 'CALL_DEBIT_VERTICAL', 'CALL_BUTTERFLY'])
async def test_current_native_entry_supports_route_and_exact_economic_leg_vector(family):
    request, provider, guardian, now = fixture(plan_override=plan(family), assessment_phase='ENTRY',
        maximum=None, margin='100')
    registry = OptionEntryPolicies(fallback=provider)
    evidence = await registry.policy(request)
    assert evidence.method == 'BROKER_WHAT_IF' and evidence.paper_model is None
    assert evidence.certification is None and evidence.opening_fee_cash == evidence.closing_fee_cash == '1'
    assert evidence.source_ref.startswith('native-entry-')
    assert evidence.as_of == utc_string(NOW) and evidence.expires_at == utc_string(NOW + timedelta(seconds=30))
    previews = guardian.admission_activation.runner.preview_option_order
    opening, closing = [call.args[0] for call in previews.await_args_list]
    assert [(leg.side, leg.ratio) for leg in opening.legs] == [
        ('BUY' if leg.ratio > 0 else 'SELL', abs(leg.ratio)) for leg in request.spec.legs]
    assert [(leg.side, leg.ratio) for leg in closing.legs] == [
        ('SELL' if leg.ratio > 0 else 'BUY', abs(leg.ratio)) for leg in request.spec.legs]
    assert opening.signed_limit == '0.93' and closing.signed_limit == '-0.45'
    await registry.validate_current(request, evidence)
    assert previews.await_count == 2
    now[0] += timedelta(seconds=6)
    await registry.validate_current(request, evidence)
    assert previews.await_count == 2  # Retain the original exact native proof.
    now[0] += timedelta(seconds=24)
    with pytest.raises(OptionDomainError, match='EXPOSURE_ESTIMATE_EXPIRED'):
        await registry.validate_current(request, evidence)
    assert previews.await_count == 2


@pytest.mark.asyncio
async def test_actual_current_session_can_price_zero_dte_without_premarket_model_whitelist():
    request, provider, _, _ = fixture(plan_override=plan('CALL_DEBIT_VERTICAL', expiry='2026-10-28'),
        assessment_phase='ENTRY', maximum=None, margin='100')
    assert (await provider.policy(request)).method == 'BROKER_WHAT_IF'


@pytest.mark.asyncio
async def test_missing_native_fee_estimate_remains_unknown_even_with_executable_route():
    request, provider, guardian, _ = fixture(plan_override=plan('LONG_CALL'), assessment_phase='ENTRY',
        maximum=None, estimate=None, margin='100')
    with pytest.raises(OptionDomainError, match='FEE_ESTIMATE_UNAVAILABLE'):
        await provider.policy(request)
    assert not provider._cache
    assert guardian.admission_activation.runner.preview_option_order.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('estimate', [None, '1.7976931348623157e308', '1'])
async def test_native_usd_upper_fee_observation_can_fund_without_point_estimate(estimate):
    request, provider, guardian, _ = fixture(plan_override=plan('CALL_DEBIT_VERTICAL'),
        assessment_phase='ENTRY', maximum='3.0844226', estimate=estimate, margin='100')
    evidence = await provider.policy(request)
    assert evidence.opening_fee_cash == evidence.closing_fee_cash == '3.0844226'
    assert evidence.required_cash_bound == '99.1688452'
    # Original native point estimates remain unknown, not relabelled as a cap.
    exact = guardian.admission_activation.runner.preview_option_order.await_args_list[0].args[0]
    preview = await guardian.admission_activation.runner.preview_option_order(exact)
    assert preview.estimated_fee_cash == (None if estimate != '1' else '1')
    assert preview.native_costs.max_cash == '3.0844226'


@pytest.mark.asyncio
async def test_missing_native_short_margin_does_not_become_a_local_funding_guess():
    request, provider, _, _ = fixture(plan_override=plan('CALL_BUTTERFLY'), assessment_phase='ENTRY',
        maximum=None, margin=None)
    with pytest.raises(OptionDomainError, match='NATIVE_MARGIN_UNAVAILABLE'):
        await provider.policy(request)
    assert not provider._cache


@pytest.mark.asyncio
@pytest.mark.parametrize('elapsed', [-1, 5])
async def test_native_cost_source_clocks_are_not_refreshed_to_collection_time(elapsed):
    request, provider, guardian, now = fixture(plan_override=plan('LONG_CALL'), assessment_phase='ENTRY',
        maximum=None, margin='100')
    native_preview = guardian.admission_activation.runner.preview_option_order.side_effect
    async def preview(command):
        result = await native_preview(command)
        if command.legs[0].position_effect == 'CLOSE':
            now[0] += timedelta(seconds=elapsed)
        return result
    guardian.admission_activation.runner.preview_option_order.side_effect = preview
    code = 'NATIVE_ENTRY_CALENDAR_INVALID' if elapsed < 0 else 'EXPOSURE_ESTIMATE_EXPIRED'
    with pytest.raises(OptionDomainError, match=code):
        await provider.policy(request)
    assert not provider._cache


@pytest.mark.asyncio
async def test_closed_session_refuses_before_any_native_order_preview():
    request, provider, guardian, now = fixture(plan_override=plan('CALL_BUTTERFLY'), assessment_phase='ENTRY',
        maximum=None, margin='100')
    now[0] = NOW.replace(hour=12)
    with pytest.raises(OptionDomainError, match='NATIVE_ENTRY_CALENDAR_INVALID'):
        await provider.policy(request)
    guardian.admission_activation.runner.preview_option_order.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('change', [dict(environment='LIVE'), dict(broker='ALPACA')])
async def test_native_paper_path_does_not_expand_execution_identity(change):
    request, provider, guardian, _ = fixture(plan_override=plan('LONG_CALL'), assessment_phase='ENTRY')
    changed = request.context.model_copy(update=change)
    request = request.model_copy(update={'context': changed,
        'spec': request.spec.model_copy(update={'execution_target': changed})})
    with pytest.raises(OptionDomainError, match='PAPER_MODEL_SCOPE_UNSUPPORTED'):
        await provider.policy(request)
    guardian.market.calendar.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_fee_proof_cannot_be_reused_for_another_exact_order():
    request, provider, guardian, _ = fixture(plan_override=plan('CALL_DEBIT_VERTICAL'), assessment_phase='ENTRY',
        maximum=None, margin='100')
    native_preview = guardian.admission_activation.runner.preview_option_order.side_effect
    original = []
    async def preview(command):
        if original:
            return original[0]
        result = await native_preview(command)
        original.append(result)
        return result
    guardian.admission_activation.runner.preview_option_order.side_effect = preview
    with pytest.raises(OptionDomainError, match='NATIVE_ENTRY_COST_INVALID'):
        await provider.policy(request)
    assert not provider._cache


@pytest.mark.asyncio
async def test_new_assessment_recollects_costs_while_claim_keeps_original_handoff():
    request, provider, guardian, now = fixture(plan_override=plan('CALL_DEBIT_VERTICAL'),
        assessment_phase='ENTRY', maximum=None, margin='100')
    first = await provider.policy(request)
    now[0] += timedelta(seconds=6)
    await provider.validate_current(request, first)
    assert guardian.admission_activation.runner.preview_option_order.await_count == 2
    second = await provider.policy(request)
    assert guardian.admission_activation.runner.preview_option_order.await_count == 4
    assert second.as_of == utc_string(now[0])
    assert first.as_of == utc_string(NOW)
