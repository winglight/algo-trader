"""Synthetic source definitions only: no broker/network or account changes."""
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace as N
from datetime import timedelta
import pytest
from ati_shared_sdk.common.options.canonical import utc_string, digest
from ati_shared_sdk.common.options.entry_risk import OptionEntryPolicyEvidence
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.risk_service.registered_option_fees import RegisteredOptionFees
from src.risk_service.paper_entry_policy import PaperNativeEntryPolicies
from .test_paper_entry_provider import fixture, NOW


def definition(request):
    return dict(context=request.context.model_dump(mode='json'), policy_id='synthetic-fees', revision=1,
        source_document_hash='a'*64, source_reference='synthetic-reviewed-source',
        coverage='ALL_COMMISSION_EXCHANGE_CLEARING_REGULATORY_FEES_PER_ATTEMPT',
        structures=['LONG_STRANGLE'], underlying='QQQ', expiry_from='2026-10-29', expiry_through='2026-11-01',
        strike_min='700', strike_max='750', max_abs_order_price='5', max_groups=2, max_attempts=3, opening_fixed_cash='0.1', opening_per_contract_cash='0.7',
        closing_fixed_cash='0.2', closing_per_contract_cash='0.8',
        as_of=utc_string(NOW-timedelta(days=1)), expires_at=utc_string(NOW+timedelta(days=1)))


class Definitions:
    def __init__(self): self.rows = {}
    @asynccontextmanager
    async def sessions(self): yield self
    async def execute(self, sql, args):
        key = args['key'],args['id'],args['revision']
        if 'INSERT' in sql:
            self.rows.setdefault(key, dict(definition_hash=args['hash'],definition=args['payload']))
        return N(mappings=lambda: N(first=lambda: self.rows.get(key)))


async def configured(request, provider, change=None, db=None):
    raw = definition(request)
    if change: raw.update(change)
    registry = RegisteredOptionFees([raw])
    await registry.initialize((db or Definitions()).sessions)
    provider.fee_sources = registry
    return registry


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['ENTRY','PLAN_REVIEW'])
async def test_independent_source_avoids_empty_reverse_order_but_keeps_real_open(phase):
    request, provider, guardian, now = fixture(assessment_phase=phase, maximum=None, estimate=None,
        close_error=OptionDomainError('IB201','Synthetic reverse CLOSE denied'))
    registry = await configured(request,provider)
    policy = await provider.policy(request)
    assert policy.method == 'NATIVE_OPEN_REGISTERED_FEES' and policy.certification is None
    assert policy.paper_model is None
    assert policy.opening_fee_cash == '1.5' and policy.closing_fee_cash == '5.4'
    assert policy.required_cash_bound == '102.9'
    assert policy.registered_fee_model.opening_preview['native_costs']['max_cash'] is None
    calls = guardian.admission_activation.runner.preview_option_order.await_args_list
    assert len(calls)==1 and {x.position_effect for x in calls[0].args[0].legs}=={'OPEN'}
    assert calls[0].args[0].authorization_ref == 'BROKER_PREVIEW_NO_EXECUTION_AUTHORITY'
    assert await provider.policy(request) == policy
    restored = PaperNativeEntryPolicies(guardian, clock=lambda:now[0],fee_sources=registry)
    await restored.validate_current(request,policy)
    assert guardian.admission_activation.runner.preview_option_order.await_count==1
    # Source withdrawal invalidates retained claims, never renews observations.
    restored.fee_sources = RegisteredOptionFees()
    with pytest.raises(OptionDomainError, match='FEE_POLICY_CHANGED'):
        await restored.validate_current(request,policy)


@pytest.mark.asyncio
async def test_real_open_rejection_is_never_replaced_with_fee_policy():
    request, provider, guardian, _ = fixture()
    await configured(request,provider)
    guardian.admission_activation.runner.preview_option_order.side_effect=OptionDomainError('IB201','Real OPEN denied')
    with pytest.raises(OptionDomainError,match='IB201'): await provider.policy(request)
    assert not provider._cache


@pytest.mark.asyncio
@pytest.mark.parametrize('change', [dict(underlying='SPY'),dict(max_groups=1,max_attempts=2),
    dict(expires_at=utc_string(NOW)),dict(strike_max='720'),dict(max_abs_order_price='0.92'),dict(context=dict(broker='IBKR',environment='PAPER',account_id='synthetic-paper',profile_id='fixture-profile',expected_generation=53))])
async def test_configured_scope_gaps_do_not_fallback_to_native_close(change):
    request, provider, guardian, _ = fixture()
    await configured(request,provider,change)
    with pytest.raises(OptionDomainError,match='FEE_POLICY_SCOPE_UNAVAILABLE'): await provider.policy(request)
    assert guardian.admission_activation.runner.preview_option_order.await_count==0


@pytest.mark.asyncio
async def test_registry_revision_is_immutable_and_uninitialized_is_unusable():
    request, provider, _, _ = fixture()
    db=Definitions()
    raw=definition(request)
    reg=RegisteredOptionFees([raw])
    with pytest.raises(OptionDomainError,match='FEE_POLICY_UNAVAILABLE'): reg.resolve(request.spec,now=NOW)
    await reg.initialize(db.sessions)
    changed=RegisteredOptionFees([{**raw,'closing_per_contract_cash':'0'}])
    with pytest.raises(OptionDomainError,match='FEE_POLICY_CONFLICT'): await changed.initialize(db.sessions)
    assert not changed.initialized


@pytest.mark.asyncio
@pytest.mark.parametrize('mutation', ['fee','open','method','source','amount','native_hash','native_scope','native_time'])
async def test_retained_proof_cannot_relabel_or_edit_sources(mutation):
    request, provider, _, _ = fixture()
    await configured(request,provider)
    policy=await provider.policy(request); raw=policy.model_dump(mode='json')
    proof=raw['registered_fee_model']
    if mutation=='fee': proof['fee_policy']['closing_per_contract_cash']='0'
    if mutation=='open': proof['opening_request']['legs'][0]['position_effect']='CLOSE'
    if mutation=='method': raw['method']='BROKER_WHAT_IF'
    if mutation=='source': raw['source_ref']='native-entry-fake'
    if mutation=='native_scope': proof['opening_preview']['native_costs']['scope']['account']='other'
    if mutation=='native_time': proof['opening_preview']['observed_at']=utc_string(NOW+timedelta(seconds=1))
    if mutation=='native_hash': proof['opening_preview']['native_costs']['request_hash']='b'*64
    if mutation=='amount': raw['required_cash_bound']='0'
    with pytest.raises((ValueError,OptionDomainError)): OptionEntryPolicyEvidence.model_validate(raw)


@pytest.mark.asyncio
async def test_no_registry_retains_explicit_unknown_and_native_close_failure():
    request, provider, guardian, _ = fixture(close_error=OptionDomainError('IB201','Unsupported reverse close'))
    provider.fee_sources=RegisteredOptionFees()
    with pytest.raises(OptionDomainError,match='IB201'): await provider.policy(request)
    assert guardian.admission_activation.runner.preview_option_order.await_count==2


@pytest.mark.asyncio
async def test_initial_assessment_refreshes_open_after_five_seconds_without_close():
    request, provider, guardian, now = fixture(assessment_phase='ENTRY')
    await configured(request,provider)
    first=await provider.policy(request)
    now[0]+=timedelta(seconds=6)
    second=await provider.policy(request)
    assert first != second and first.as_of != second.as_of
    assert guardian.admission_activation.runner.preview_option_order.await_count == 2
    assert all(c.args[0].legs[0].position_effect == 'OPEN' for c in guardian.admission_activation.runner.preview_option_order.await_args_list)
    # This is a different assessment; the retained old proof is not renewed.
    await provider.validate_current(request,first)
    assert first.as_of == utc_string(NOW)


@pytest.mark.asyncio
@pytest.mark.parametrize('withdraw', [False, True])
async def test_real_risk_prepare_and_guardian_claim_use_independent_fees(withdraw):
    from datetime import datetime
    from unittest.mock import patch, AsyncMock
    from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
    from ati_shared_sdk.common.options.protection import ProtectionOrdersEvidence
    from .test_paper_native_prepare_chain import harness
    h=await harness()
    request=OptionEntryRequest(context=h.spec.execution_target,spec=h.spec,command_id='mixed-prepare',
        round_id='mixed-round',order_group_id='mixed-group',intent_id='mixed-intent')
    raw=definition(request)
    raw.update(underlying=h.spec.legs[0].contract.underlying,
        expiry_from=min(x.contract.expiry for x in h.spec.legs),
        expiry_through=max(x.contract.expiry for x in h.spec.legs),
        strike_min='1',strike_max='10000',max_abs_order_price='100',
        as_of=utc_string(h.moment[0]-timedelta(days=1)),expires_at=utc_string(h.moment[0]+timedelta(days=1)))
    reg=RegisteredOptionFees([raw]);await reg.initialize(Definitions().sessions)
    h.policies.fallback.fee_sources=reg
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return h.moment[0] if tz else h.moment[0].replace(tzinfo=None)
    with patch('src.risk_service.options_entry_service.datetime',Clock):
        await h.service.prepare(request)
    details=await h.protection.get(h.protection.session_id(request.context,request.round_id),request.context)
    policy=details.entry_authorization.risk_evidence.policy
    assert policy.method=='NATIVE_OPEN_REGISTERED_FEES'
    assert details.entry_authorization.risk_evidence.metrics.total_fee_bound_cash=='9.9'
    assert len(h.runner.previews)==1 and len(h.db.claims)==1
    command=details.entry_authorization.command
    async def empty_orders(query):
        body=dict(query=query.model_dump(mode='json'),ownership=h.account.snapshot.return_value.ownership.model_dump(mode='json'),
            financial_sequence=1,raw_sequence=1,groups=[],lots=[])
        return ProtectionOrdersEvidence.model_validate(dict(**body,checkpoint=digest(body)))
    h.orders.protection_snapshot=AsyncMock(side_effect=empty_orders)
    if withdraw:
        h.policies.fallback.fee_sources=RegisteredOptionFees()
        with pytest.raises(OptionDomainError,match='FEE_POLICY_CHANGED'):
            await h.guardian.entry_authority(command,expected_version=1)
    else:
        assert (await h.guardian.entry_authority(command,expected_version=1))['status']=='COMMITTED'
        approval=await h.guardian.entry_authority(command)
        approval.check(command,h.moment[0])
    h.runner.send.assert_not_awaited()
    assert len(h.runner.previews)==1
