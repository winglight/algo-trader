"""Native Account blockers survive Risk DTO validation and Local projection."""
import json
from pathlib import Path
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock, patch

import pytest

from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot
from ati_shared_sdk.common.options.account_evidence import account_readiness_reasons, reconcile_account
from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.entry_client import OptionEntryClient
from ati_shared_sdk.common.options.entry_risk import OptionEntryPolicyEvidence, OptionEntryRequest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_options.service import LocalOptionsService
from src.risk_service.account_evidence_errors import AccountEvidenceIncomplete, OMITTED_CODE, refusal_reasons
from src.risk_service.exposure_activation import AccountAdmissionActivation
from src.risk_service.options_entry_service import OptionEntryService
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from tests.risk_service.test_settings_backed_admission import snapshot


NOW=datetime(2026,10,5,14,tzinfo=timezone.utc)


def entry_request():
    wire = json.loads((Path(__file__).parents[1] / 'orders/fixtures/options-journal.json').read_text())['spec']
    spec = OptionExecutionSpec.model_validate(wire)
    return OptionEntryRequest(context=spec.execution_target, spec=spec, command_id='read-only-entry',
        round_id='read-only-round', order_group_id='read-only-group', intent_id='read-only-intent')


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
async def test_admission_activation_refusal_reaches_read_only_evaluation(monkeypatch,caplog):
    request,account,risk=service_for('activation',monkeypatch)
    original=account.model_dump(mode='json')
    async def response(path,target,body):
        incoming=OptionEntryRequest.model_validate(body)
        assert incoming==request and target==request.context
        assert path.endswith('/evaluations')
        return (await risk.evaluate(incoming)).model_dump(mode='json')
    client=OptionEntryClient.__new__(OptionEntryClient)
    client._response=AsyncMock(side_effect=response)
    decision=await client.evaluate(request)
    assert not decision.allowed and decision.evidence is None
    assert decision.reasons==['ACCOUNT_RECONCILIATION_REQUIRED','UNOWNED_ORDERS']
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
