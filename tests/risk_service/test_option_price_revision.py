"""Risk adapter semantics over validated protection envelopes; no broker or DB IO."""
import json
from pathlib import Path
from copy import deepcopy
from decimal import Decimal
import pytest
from ati_shared_sdk.common.options.models import OptionExecutionSpec, OptionExitPolicy
from ati_shared_sdk.common.options.protection import ProtectionDetails, ProtectionTighten
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.risk_service.options_protection import OptionProtectionRepository

FIXTURE=Path(__file__).parents[3]/'ati-shared-sdk/tests/options/fixtures/golden-lifecycle.json'

class Repository(OptionProtectionRepository):
    def __init__(self, value):self.value=value;self.saved=[]
    async def _read(self, session, identity, target):return self.value
    async def _command(self,target,command_id,operation,body,apply,**kw):return await apply(None)
    async def _save(self,session,details,operation,**kw):self.value=details;self.saved.append(operation);return details


def scenario():
    golden=json.loads(FIXTURE.read_text());spec=OptionExecutionSpec.model_validate(golden['plan']['spec'])
    state={**golden['protection_at_prepare'],'status':'ARMED','effective_stop_value':str(Decimal(spec.exit_policy.initial_stop_value)+Decimal('.2'))}
    value=ProtectionDetails(session=state,spec=spec,reservation_id='reservation',health_reasons=[],active_close_intent_id=None,close_reason=None,requested_groups=None)
    return Repository(value),spec


def command(repo,spec,**updates):
    policy=spec.exit_policy.model_dump(mode='json');policy['take_profit_value']=str(Decimal(policy['take_profit_value'])+1)
    data=dict(context=spec.execution_target,command_id='revision',expected_version=repo.value.session.resource_version,new_stop_value=spec.exit_policy.initial_stop_value,reason='USER',exit_policy=OptionExitPolicy.model_validate(policy),price_revision=True)
    data.update(updates);return ProtectionTighten(**data)


@pytest.mark.asyncio
async def test_risk_adapter_applies_explicit_fixed_price_revision_without_cost_mutation():
    repo,spec=scenario();old=repo.value
    result=await repo.change(old.session.protection_session_id,command(repo,spec))
    assert result.spec==spec and result.session.actual_legs==old.session.actual_legs
    assert result.session.effective_stop_value==spec.exit_policy.initial_stop_value
    assert result.exit_policy_override.take_profit_value!=spec.exit_policy.take_profit_value
    assert repo.saved==['REVISE_PRICES']


@pytest.mark.asyncio
async def test_revision_requires_current_version_reconciled_holding_and_original_floor():
    for kind in ['stale','exit','floor','missing_policy']:
        repo,spec=scenario();kwargs={}
        if kind=='stale':kwargs['expected_version']=999
        if kind=='exit':repo.value=repo._change(repo.value,session={'status':'EXIT_REQUESTED'})
        if kind=='floor':
            wire=spec.exit_policy.model_dump(mode='json');wire['initial_stop_value']='-999';kwargs.update(exit_policy=OptionExitPolicy.model_validate(wire),new_stop_value='-999')
        if kind=='missing_policy':kwargs.update(exit_policy=None)
        with pytest.raises(OptionDomainError):await repo.change(repo.value.session.protection_session_id,command(repo,spec,**kwargs))
        assert not repo.saved


@pytest.mark.asyncio
async def test_legacy_tighten_still_refuses_to_restore_a_lower_fixed_stop():
    repo,spec=scenario()
    with pytest.raises(OptionDomainError,match='STOP_LOOSENING_FORBIDDEN'):
        await repo.change(repo.value.session.protection_session_id,command(repo,spec,price_revision=False))
    assert not repo.saved
