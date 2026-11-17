"""Native Account blockers survive Risk DTO validation and Local projection."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock, patch

import pytest

from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot
from ati_shared_sdk.common.options.account_evidence import account_readiness_reasons, reconcile_account
from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.entry_client import OptionEntryClient, OptionEntryOutcome
from ati_shared_sdk.common.options.entry_risk import OptionEntryPolicyEvidence, OptionEntryRequest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_options.service import LocalOptionsService
from src.risk_service.account_evidence_errors import AccountEvidenceIncomplete, OMITTED_CODE, refusal_reasons
from src.risk_service.exposure_activation import AccountAdmissionActivation
from src.risk_service.options_entry_service import OptionEntryService
from tests.risk_service.test_options_entry_waiting import request as entry_request
from tests.risk_service.test_settings_backed_admission import snapshot


NOW=datetime(2026,10,5,14,tzinfo=timezone.utc)


def incomplete_account(target,*,extra_reasons=(),refs=('native-order-17',)):
    original=snapshot(target=target,now=NOW)
    observed=original.observation.model_copy(update=dict(open_order_refs=list(refs),unowned_order_refs=list(refs)))
    financial=reconcile_account(observed,original.ownership)
    reasons=sorted(set(financial.blocking_reasons) | set(extra_reasons) | account_readiness_reasons(
        observed,original.ownership,original.capabilities,NOW))
    raw=financial.model_dump(mode='json')
    raw.update(capabilities=original.capabilities.model_dump(mode='json'),account_sequence=original.account_sequence,
        recorded_at=utc_string(NOW),complete=False,blocking_reasons=reasons,
        checkpoint=digest(dict(evidence=financial.checkpoint,capabilities=original.capabilities.model_dump(mode='json'),
            account_sequence=original.account_sequence,blocking_reasons=reasons)))
    return AccountEvidenceSnapshot.model_validate(raw)


def service_for(source,monkeypatch,*,account=None):
    request=entry_request()
    account=account or incomplete_account(request.context)
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return NOW
    monkeypatch.setattr('src.risk_service.options_entry_service.datetime',Clock)
    monkeypatch.setattr('src.risk_service.options_entry_resolution.datetime',Clock)
    policy=OptionEntryPolicyEvidence(context=request.context,
        plan_hash=content_hash('OptionExecutionSpec',request.spec.model_dump(mode='json')),
        policy_id='trusted-test-bounds',revision=1,source_ref='native-test-source',method='CERTIFIED_CONSERVATIVE',
        certification='PAPER_CERTIFIED',required_cash_bound='100',required_buying_power_bound='100',
        incremental_risk_cash_bound='100',assignment_cash_requirement='100',opening_fee_cash='1',closing_fee_cash='1',
        as_of=utc_string(NOW),expires_at=utc_string(NOW+timedelta(seconds=30)))
    repository=N(session_id=lambda *_:'protected-round',exposure=N(evaluate_requirements=AsyncMock()))
    @asynccontextmanager
    async def quotes(_):yield None
    guardian=N(repository=repository,require_new_entry=Mock(),preparation_quotes=quotes,
        _orders=Mock(side_effect=AssertionError('Incomplete evidence must never claim a writer.')),
        account=N(snapshot=AsyncMock(return_value=account)),
        market=N(calendar=AsyncMock(return_value=N(expires_at=utc_string(NOW+timedelta(seconds=30)))),
            snapshot=AsyncMock(return_value=N(recovery_context=None,expires_at=utc_string(NOW+timedelta(seconds=3))))))
    if source=='activation':
        writer=N(context=request.context,checked_at=utc_string(NOW),valid_until=utc_string(NOW+timedelta(seconds=30)))
        fence=N(context=request.context,required=True,checked_at=writer.checked_at,valid_until=writer.valid_until)
        async def check(target):
            AccountAdmissionActivation._check(target,writer,fence,account,NOW)
        guardian.admission_activation=N(ensure_current=AsyncMock(side_effect=check),check_entry_phase=AsyncMock())
    service=OptionEntryService(guardian,policies=N(policy=AsyncMock(return_value=policy)))
    service.previous=AsyncMock(return_value=None)
    return request,account,service


@pytest.mark.asyncio
@pytest.mark.parametrize('source',['activation','assessment'])
async def test_native_unowned_order_refusal_reaches_evaluate_and_local_round(source,monkeypatch,caplog):
    request,account,risk=service_for(source,monkeypatch)
    original=account.model_dump(mode='json')
    async def response(path,target,body):
        incoming=OptionEntryRequest.model_validate(body)
        assert incoming==request and target==request.context
        if path.endswith('/evaluations'):
            return (await risk.evaluate(incoming)).model_dump(mode='json')
        return await risk.outcome(incoming)
    client=OptionEntryClient.__new__(OptionEntryClient)
    client._response=AsyncMock(side_effect=response)
    decision=await client.evaluate(request)
    assert not decision.allowed and decision.evidence is None
    assert decision.reasons==['ACCOUNT_RECONCILIATION_REQUIRED','UNOWNED_ORDERS']
    state=dict(round_id=request.round_id,state='PREPARING',entry_request=request.model_dump(mode='json'),
        reasons=[],grant=dict(status='CLAIMED'),preparation=None,accepted=None,entry_counted=False)
    local=LocalOptionsService.__new__(LocalOptionsService)
    local.worker_lock=lambda _:asyncio.Lock()
    local.repository=N(round=AsyncMock(return_value=state),transition=AsyncMock())
    local.guard=N(guard=AsyncMock());local.new_entry_enabled=True;local.risk=client;local.product_access=None
    async def resolve(_,incoming,**kwargs):
        return OptionEntryOutcome.create(incoming,kwargs['state'],reasons=kwargs['reasons']) if kwargs else None
    with patch('src.risk_service.options_entry_resolution.resolve',AsyncMock(side_effect=resolve)) as fence:
        result=await local.advance(request.round_id)
    assert result['state']=='PREPARING' and not result['entry_counted']
    assert result['reasons']==decision.reasons
    assert all(not call.kwargs for call in fence.await_args_list)
    assert fence.await_count==2
    local.repository.transition.assert_awaited_once_with(request.round_id,'PREPARING',result)
    assert OptionEntryOutcome.model_validate(result['resolution']).state=='WAITING'
    assert result['grant']['status']=='CLAIMED'
    risk.guardian._orders.assert_not_called()
    risk.repository.exposure.evaluate_requirements.assert_not_awaited()
    assert account.model_dump(mode='json')==original
    records=[record.account_evidence_diagnostic for record in caplog.records if hasattr(record,'account_evidence_diagnostic')]
    assert records and all(record['account_checkpoint']==account.checkpoint for record in records)
    assert all(record['unowned_order_refs']==['native-order-17'] for record in records)
    assert all(record['blocking_reasons']==['UNOWNED_ORDERS'] for record in records)
    assert account.checkpoint in caplog.text and 'native-order-17' in caplog.text


@pytest.mark.asyncio
async def test_reason_details_are_bounded_without_turning_incomplete_evidence_into_a_pass(monkeypatch,caplog):
    request=entry_request()
    unsafe='DO_NOT_LOG_THIS_SECRET\nhttps://user:credential@example.invalid/'
    refs=tuple('native-order-'+str(i) for i in range(20))+(unsafe,)
    account=incomplete_account(request.context,extra_reasons=[unsafe,*('REASON_'+str(i) for i in range(120))],refs=refs)
    _,_,service=service_for('activation',monkeypatch,account=account)
    decision=await service.evaluate(request)
    assert not decision.allowed and decision.evidence is None
    assert decision.reasons[0]=='ACCOUNT_RECONCILIATION_REQUIRED' and OMITTED_CODE in decision.reasons
    assert len(decision.reasons)<=100 and all(1<=len(code)<=128 for code in decision.reasons)
    # The same bounded reasons can be retained by the existing Local DTO.
    assert OptionEntryOutcome.create(request,'REJECTED',reasons=decision.reasons).state=='REJECTED'
    diagnostic=next(record.account_evidence_diagnostic for record in caplog.records if hasattr(record,'account_evidence_diagnostic'))
    assert diagnostic['account_checkpoint']==account.checkpoint
    assert diagnostic['blocking_reason_count']==len(account.blocking_reasons)
    assert diagnostic['omitted_blocking_reason_count']>0
    assert len(diagnostic['unowned_order_refs'])==16 and diagnostic['unowned_order_ref_count']==21
    assert unsafe not in str(diagnostic) and unsafe not in caplog.text and unsafe not in str(decision.reasons)


def test_internal_refusal_revalidates_checkpoint_and_does_not_trust_generic_exception_attributes():
    account=incomplete_account(entry_request().context)
    with pytest.raises(OptionDomainError,match='ACCOUNT_EVIDENCE_INVALID'):
        AccountEvidenceIncomplete(account.model_copy(update={'checkpoint':'0'*64}))
    plain=OptionDomainError('ACCOUNT_RECONCILIATION_REQUIRED','Keep original refusal behavior.')
    plain.blocking_reasons=['UNOWNED_ORDERS']
    plain.reason_codes=['ACCOUNT_RECONCILIATION_REQUIRED','UNOWNED_ORDERS']
    assert refusal_reasons(plain)==['ACCOUNT_RECONCILIATION_REQUIRED']


@pytest.mark.asyncio
async def test_ordinary_domain_refusals_keep_single_code_and_server_failures_still_raise(monkeypatch):
    request,_,service=service_for('assessment',monkeypatch)
    plain=OptionDomainError('ENTRY_WINDOW_CLOSED','Original rejection.')
    service.evidence=AsyncMock(side_effect=plain)
    decision=await service.evaluate(request)
    assert decision.reasons==['ENTRY_WINDOW_CLOSED']
    failure=OptionDomainError('ACCOUNT_EVIDENCE_RESPONSE_INVALID','Internal upstream failure.',status=502)
    service.prepare=AsyncMock(side_effect=failure)
    with patch('src.risk_service.options_entry_resolution.resolve',AsyncMock(return_value=None)):
        with pytest.raises(OptionDomainError) as caught:
            await service.outcome(request)
    assert caught.value is failure


@pytest.mark.asyncio
async def test_incomplete_account_wait_does_not_outlive_confirmed_entry_window(monkeypatch):
    request, _, service = service_for('activation', monkeypatch)
    expires = NOW + timedelta(minutes=1)
    request = request.model_copy(update={'entry_expires_at': utc_string(expires)})
    class ExpiredClock(datetime):
        @classmethod
        def now(cls, tz=None): return expires
    monkeypatch.setattr('src.risk_service.options_entry_resolution.datetime', ExpiredClock)
    async def resolve(_, incoming, **kwargs):
        return OptionEntryOutcome.create(incoming, kwargs['state'], reasons=kwargs['reasons']) if kwargs else None
    with patch('src.risk_service.options_entry_resolution.resolve', AsyncMock(side_effect=resolve)) as fence:
        result = OptionEntryOutcome.model_validate(await service.outcome(request))
    assert result.state == 'REJECTED' and result.reasons == ['ENTRY_WINDOW_CLOSED']
    assert fence.await_args.kwargs == dict(state='REJECTED', reasons=['ENTRY_WINDOW_CLOSED'])
    service.guardian._orders.assert_not_called()


@pytest.mark.asyncio
async def test_new_baseline_facts_continue_same_local_command_without_another_grant(monkeypatch):
    from src.risk_service.account_evidence_errors import require_complete_account
    request, _, risk = service_for('assessment', monkeypatch)
    current = [incomplete_account(request.context)]
    checked = []
    async def prepare(incoming):
        assert incoming == request
        # Exercise the actual baseline-fact guard with validated native fixtures.
        require_complete_account(current[0], phase='option_entry')
        checked.append(current[0].checkpoint)
        # Fresh baseline evidence is not a license to bypass a price trigger.
        raise OptionDomainError('ENTRY_TRIGGER_NOT_MET', 'Awaiting the frozen entry trigger.')
    risk.prepare = AsyncMock(side_effect=prepare)
    async def prepare_outcome(incoming):
        return OptionEntryOutcome.model_validate(await risk.outcome(incoming))
    state = dict(round_id=request.round_id, state='PREPARING', entry_request=request.model_dump(mode='json'),
        reasons=[], grant=dict(status='CLAIMED', grant_id='original-grant'),
        preparation=None, accepted=None, entry_counted=False)
    local = LocalOptionsService.__new__(LocalOptionsService)
    local.worker_lock = lambda _: asyncio.Lock()
    local.repository = N(round=AsyncMock(return_value=state), transition=AsyncMock())
    local.guard = N(guard=AsyncMock()); local.new_entry_enabled = True; local.product_access = None
    local.risk = N(prepare_outcome=AsyncMock(side_effect=prepare_outcome))
    local.grants = N(claim=AsyncMock())
    with patch('src.risk_service.options_entry_resolution.resolve', AsyncMock(return_value=None)) as fence:
        waiting = await local.advance(request.round_id)
        assert waiting['state'] == 'PREPARING' and waiting['reasons'] == ['ACCOUNT_RECONCILIATION_REQUIRED','UNOWNED_ORDERS']
        assert not checked
        current[0] = snapshot(target=request.context, now=NOW, sequence=2)
        resumed = await local.advance(request.round_id)
    assert checked == [current[0].checkpoint]
    assert resumed['state'] == 'PREPARING' and resumed['reasons'] == ['ENTRY_TRIGGER_NOT_MET']
    assert resumed['entry_request'] == request.model_dump(mode='json')
    assert resumed['grant'] == dict(status='CLAIMED', grant_id='original-grant')
    assert risk.prepare.await_count == 2 and fence.await_count == 4
    assert all(not call.kwargs for call in fence.await_args_list)
    local.grants.claim.assert_not_awaited()
