"""Profile fee consumption uses separate real BBO sides and retains refusals."""
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.errors import OptionDomainError
from src.risk_service.profile_option_fees import current_profile_source, collect_profile_fees, validate_profile_fees
from tests.risk_service.test_native_rth_entry_policy import plan
from tests.risk_service.test_paper_entry_provider import fixture, NOW


def test_source_domain_reason_wrapped_by_pydantic_is_preserved(monkeypatch):
    from pydantic import ValidationError
    from ati_shared_sdk.common.options import profile_fee_evidence
    from src.risk_service.profile_option_fees import build_profile_fee_proof
    cause = OptionDomainError('EXPOSURE_ESTIMATE_EXPIRED', 'Original source expired.',
        next_action='Acquire a new native observation; preserve the old source.')
    wrapped = ValidationError.from_exception_data('SyntheticProfileProof', [
        dict(type='value_error', loc=(), input=None, ctx={'error': cause})])
    def invalid(**_):
        raise wrapped
    monkeypatch.setattr(profile_fee_evidence, 'NativeOpenProfileFeeEvidence', invalid)
    with pytest.raises(OptionDomainError) as refusal:
        build_profile_fee_proof()
    assert refusal.value is cause
    assert refusal.value.next_action == cause.next_action


def test_malformed_proof_contract_returns_safe_typed_error_without_input():
    from src.risk_service.profile_option_fees import build_profile_fee_proof
    with pytest.raises(OptionDomainError, match='PROFILE_FEE_EVIDENCE_INVALID') as refusal:
        build_profile_fee_proof(synthetic_private_input='not-for-errors')
    assert 'not-for-errors' not in str(refusal.value)


def sources(target):
    source = N(context=target, profile_id=target.profile_id, profile_revision=4,
        connection_revision=2, config_hash='synthetic-config', config=N(routing='DIRECT'))
    response = N(configured=True, profile_id=target.profile_id, profile_source=source)
    return source, response


@pytest.mark.asyncio
async def test_unconfigured_remains_native_but_invalid_context_and_transport_do_not_fall_back():
    request, _, _, _ = fixture()
    source, response = sources(request.context)
    runner = N(current_option_fee_source=AsyncMock(return_value=response))
    assert await current_profile_source(runner, request.context) == source
    response.configured = False
    assert await current_profile_source(runner, request.context) is None
    response.configured = True
    source.context = source.context.model_copy(update={'expected_generation': 999})
    with pytest.raises(OptionDomainError, match='EXECUTION_TARGET_CHANGED'):
        await current_profile_source(runner, request.context)
    runner.current_option_fee_source.side_effect = OptionDomainError('SOURCE_UNAVAILABLE', 'synthetic')
    with pytest.raises(OptionDomainError, match='SOURCE_UNAVAILABLE'):
        await current_profile_source(runner, request.context)


def scenario(*, complete=True, changed=False, missing=False):
    request, provider, guardian, _ = fixture(plan_override=plan('CALL_DEBIT_VERTICAL'), assessment_phase='ENTRY', margin='100')
    source, _ = sources(request.context)
    quotes = [N(contract_id=leg.contract.contract_id, bid=str(2 + i), ask=str(2.1 + i))
        for i, leg in enumerate(request.spec.legs)]
    if missing:
        quotes[0].ask = None
    async def snapshot(query):
        return N(query=query, quotes=quotes, missing_contract_ids=[])
    guardian.market.snapshot = AsyncMock(side_effect=snapshot)
    async def estimate(query):
        return N(profile_source=N(context=request.context) if changed else source,
            estimate=N(complete=complete, query=query))
    runner = guardian.admission_activation.runner
    runner.estimate_option_fees = AsyncMock(side_effect=estimate)
    return request, provider, guardian, source


@pytest.mark.asyncio
async def test_open_and_close_queries_use_actual_individual_bbo_not_the_net_limit():
    request, _, guardian, source = scenario()
    runner = guardian.admission_activation.runner
    snapshot, opening, closing = await collect_profile_fees(runner, guardian.market, request, source, now=NOW)
    assert [x.premium for x in opening.query.premiums] == ['2.1', '3']
    assert [x.premium for x in closing.query.premiums] == ['2', '3.1']
    assert opening.query.action == 'OPEN' and closing.query.action == 'CLOSE'
    assert opening.query.venue is None and opening.query.liquidity == 'UNKNOWN'
    assert opening.query.order_kind == 'COMPLEX' and opening.query.attempts == 1
    assert closing.query.attempts == request.spec.order_policy.max_attempts
    assert opening.query.groups == request.spec.groups
    runner.preview_option_order.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('changes,code', [
    ({'complete': False}, 'PROFILE_FEE_ESTIMATE_INCOMPLETE'),
    ({'changed': True}, 'FEE_PROFILE_SOURCE_CHANGED'),
    ({'missing': True}, 'PROFILE_FEE_PREMIUM_UNAVAILABLE'),
])
async def test_unknown_charge_changed_source_or_missing_side_is_not_replaced(changes, code):
    request, _, guardian, source = scenario(**changes)
    runner = guardian.admission_activation.runner
    with pytest.raises(OptionDomainError, match=code):
        await collect_profile_fees(runner, guardian.market, request, source, now=NOW)
    runner.preview_option_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_partial_profile_does_not_block_valid_actual_native_fee_observations():
    request, provider, guardian, source = scenario(complete=False)
    runner = guardian.admission_activation.runner
    runner.current_option_fee_source = AsyncMock(return_value=N(
        configured=True, profile_id=request.context.profile_id, profile_source=source))
    policy = await provider.policy(request)
    assert policy.method == 'BROKER_WHAT_IF'
    assert runner.preview_option_order.await_count == 2


@pytest.mark.asyncio
async def test_official_partial_smart_estimate_retains_missing_components_in_refusal():
    from ati_shared_sdk.common.options.ibkr_fees import (
        IBKROptionFeeConfig, IBKROptionFeeProfileSource, IBKROptionFeeEstimateResponse, config_hash, estimate)
    request, provider, guardian, _ = scenario()
    config = IBKROptionFeeConfig(monthly_contracts=0)
    source = IBKROptionFeeProfileSource(context=request.context, profile_id=request.context.profile_id,
        profile_revision=4, connection_revision=2, config=config, config_hash=config_hash(config))
    runner = guardian.admission_activation.runner
    runner.current_option_fee_source = AsyncMock(return_value=N(
        configured=True, profile_id=request.context.profile_id, profile_source=source))
    async def actual_estimate(query):
        return IBKROptionFeeEstimateResponse(profile_source=source, estimate=estimate(config, query))
    runner.estimate_option_fees.side_effect = actual_estimate
    with pytest.raises(OptionDomainError, match='PROFILE_FEE_ESTIMATE_INCOMPLETE') as refusal:
        await collect_profile_fees(runner, guardian.market, request, source, now=NOW)
    assert 'EXCHANGE_EXECUTION_CONDITIONS_UNKNOWN' in refusal.value.message
    assert 'TAX_RATE_OR_TAXABLE_BASE_UNKNOWN' in refusal.value.message
    assert 'INTRODUCER_CHARGE_UNKNOWN' in refusal.value.message
    # The provider uses real native costs and skips redundant BBO collection
    # when the SMART venue is already known to be unknown.
    guardian.market.snapshot.reset_mock()
    assert (await provider.policy(request)).method == 'BROKER_WHAT_IF'
    guardian.market.snapshot.assert_not_awaited()
    assert runner.preview_option_order.await_count == 2


@pytest.mark.asyncio
async def test_partial_profile_keeps_actual_close_rejection_and_explains_fee_gap():
    request, provider, guardian, source = scenario(complete=False)
    runner = guardian.admission_activation.runner
    runner.current_option_fee_source = AsyncMock(return_value=N(
        configured=True, profile_id=request.context.profile_id, profile_source=source))
    preview = runner.preview_option_order.side_effect
    async def actual_read(native):
        if native.legs[0].position_effect == 'CLOSE':
            raise OptionDomainError('BROKER_CLOSE_WHAT_IF_REJECTED_201', 'Actual native CLOSE refused.')
        return await preview(native)
    runner.preview_option_order.side_effect = actual_read
    with pytest.raises(OptionDomainError, match='BROKER_CLOSE_WHAT_IF_REJECTED_201') as refusal:
        await provider.policy(request)
    assert 'Independent IB profile estimate' in refusal.value.next_action
    assert 'UNKNOWN_CHARGES' in refusal.value.next_action
    assert not provider._cache and runner.preview_option_order.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('code,falls_back', [
    ('FEE_SOURCE_VERSION_UNSUPPORTED', True), ('IBKR_FEE_CONTRACT_SCOPE_UNSUPPORTED', True),
    ('FEE_EVIDENCE_CHANGED', False), ('BROKER_OPTIONS_TRANSPORT_UNAVAILABLE', False),
])
async def test_optional_model_coverage_never_hides_source_or_transport_errors(code, falls_back):
    request, provider, guardian, source = scenario()
    runner = guardian.admission_activation.runner
    runner.current_option_fee_source = AsyncMock(return_value=N(
        configured=True, profile_id=request.context.profile_id, profile_source=source))
    runner.estimate_option_fees.side_effect = OptionDomainError(code, 'Synthetic source response.')
    if falls_back:
        assert (await provider.policy(request)).method == 'BROKER_WHAT_IF'
        assert runner.preview_option_order.await_count == 2
    else:
        with pytest.raises(OptionDomainError, match=code):
            await provider.policy(request)
        runner.preview_option_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_retained_profile_model_requires_exact_unchanged_current_source():
    from ati_shared_sdk.common.options.contract import content_hash
    request, _, _, _ = fixture()
    source, response = sources(request.context)
    retained = N(profile_fee_model=N(profile_source=source, purpose=request.assessment_phase), context=request.context,
        plan_hash=content_hash('OptionExecutionSpec', request.spec.model_dump(mode='json')),
        as_of='2026-10-28T15:00:00Z', expires_at='2026-10-28T15:00:05Z')
    runner = N(current_option_fee_source=AsyncMock(return_value=response))
    await validate_profile_fees(runner, request, retained, now=NOW)
    response.profile_source = N(context=request.context, profile_revision=5)
    with pytest.raises(OptionDomainError, match='FEE_PROFILE_SOURCE_CHANGED'):
        await validate_profile_fees(runner, request, retained, now=NOW)
