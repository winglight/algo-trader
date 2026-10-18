"""Historical reporting validates retained hashes, without new entry admission."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace as N

import pytest
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from src.options_service.performance import retained_reporting_preparation


def fixture():
    golden=json.loads((Path(__file__).resolve().parents[3]/'ati-shared-sdk/tests/options/fixtures/golden-lifecycle.json').read_text())
    spec=OptionExecutionSpec.model_validate(golden['plan']['spec'])
    reservation=golden['reservation_at_prepare'];session=golden['protection_at_prepare']
    session['plan_hash']=content_hash('OptionExecutionSpec',spec.model_dump(mode='json'))
    body=dict(context=spec.execution_target.model_dump(mode='json'),spec=spec.model_dump(mode='json'),
        round_id=session['round_id'],command_id=reservation['command_id'])
    request=N(context=spec.execution_target,spec=spec,round_id=session['round_id'],
        command_id=reservation['command_id'],model_dump=lambda **_:body)
    # Legacy calculations remain immutable source records, never current permits.
    risk=dict(request=body,account=dict(checkpoint=reservation['account_checkpoint'],legacy_semantics='retained-v1'),
        metrics=dict(required_buying_power=reservation['held_bp_cash'],incremental_max_loss_cash=reservation['held_risk_cash']))
    risk['evidence_hash']=digest(risk)
    raw=dict(request_hash=digest(body),reservation=reservation,protection=dict(session=session,
        spec=spec.model_dump(mode='json'),reservation_id=reservation['reservation_id'],
        entry_authorization=dict(claim_hash=reservation['claim_hash'],risk_evidence=risk)))
    return request,raw


def test_retained_reporting_uses_original_hashed_scope_and_does_not_rewrite_history():
    request,raw=fixture();before=deepcopy(raw)
    session,reservation=retained_reporting_preparation(request,raw)
    assert session.round_id==request.round_id and reservation.owner_id==request.round_id
    assert raw==before


@pytest.mark.parametrize('changed',['request_hash','risk_hash','context','plan','checkpoint','risk_amount'])
def test_reporting_never_accepts_changed_scope_hash_or_financial_amounts(changed):
    request,raw=fixture();risk=raw['protection']['entry_authorization']['risk_evidence']
    if changed=='request_hash':raw['request_hash']='0'*64
    if changed=='risk_hash':risk['evidence_hash']='0'*64
    if changed=='context':raw['reservation']['execution_target']['account_id']='different'
    if changed=='plan':raw['protection']['session']['plan_hash']='0'*64
    if changed=='checkpoint':raw['reservation']['account_checkpoint']='different'
    if changed=='risk_amount':
        risk['metrics']['incremental_max_loss_cash']='1'
        risk['evidence_hash']=digest({k:v for k,v in risk.items() if k!='evidence_hash'})
    with pytest.raises((OptionDomainError,ValueError)):
        retained_reporting_preparation(request,raw)
