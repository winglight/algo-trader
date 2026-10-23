"""Saving/adopting a future draft never rewrites an active confirmed plan."""
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch
import pytest
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.proposals import LocalProposalService, AdoptProposal, SaveDraft, T01_PIN
from src.options_service.repository import LocalOptionsRepository, wire
from tests.options.test_workspace_estimate_proof import saved


def environment():
    source=saved();old=source.spec.model_dump(mode='json');value=source.model_dump(mode='json');value['spec']['plan_version']=old['plan_version']+1
    # Manual source still carries its explicit per-leg audit reasons.
    for price,ref in zip(value['price_inputs'],value['spec']['exit_policy']['rule']['leg_prices']):
        price.update(selected_source='MANUAL',manual_price=ref['entry'],override_reason='Future round price revision')
    request=SaveDraft.model_validate(value);session=N(execute=AsyncMock());basket=dict(plan_version=old['plan_version'],resource_version=request.expected_version,status='RUNNING',plan=old)
    @asynccontextmanager
    async def sessions():yield session
    repo=N(sessions=sessions,basket=AsyncMock(return_value=basket),previous=AsyncMock(return_value=None),version=LocalOptionsRepository.version,
        receipt=AsyncMock(),read=AsyncMock(return_value={'execution_target':old['execution_target']}),now=AsyncMock(return_value=datetime(2026,10,5,14,tzinfo=timezone.utc)))
    service=N(repository=repo,check_plan_source=AsyncMock(),guard=N(guard=AsyncMock()))
    return LocalProposalService(service,market=None,feed='provider_native'),request,session,basket,old


@pytest.mark.asyncio
async def test_active_round_can_save_next_draft_without_changing_confirmed_plan():
    proposals,request,session,basket,old=environment()
    # Any lookup of an active round would find it, as in a real running basket.
    with patch('src.options_service.proposals.row',AsyncMock(return_value={'round_id':'active'})):
        result=await proposals.save_draft(request,'owner','next-draft')
    assert result['spec']['plan_version']==old['plan_version']+1 and basket['plan']==old
    statements=[call.args[0] for call in session.execute.await_args_list]
    assert len(statements)==2 and all('option_local_plan' not in sql and 'option_local_round' not in sql for sql in statements)
    assert 'option_local_draft' in statements[0]


@pytest.mark.asyncio
async def test_active_adoption_revises_only_the_next_draft():
    proposals,request,session,basket,old=environment();draft=request.model_dump(mode='json');draft['spec']['template_pins']=[T01_PIN]
    proposal=dict(proposal_hash='a'*64,resource_version=request.expected_version,valuation_at='2026-10-05T14:00:00Z',target_at=None,basket_hash=digest(draft),
        variants=[dict(variant_id='T01',available=True,requires_model=False,spec=draft['spec'],price_layers=[])])
    async def row(_session,sql,args):
        if 'active_basket_id' in sql:return {'round_id':'active'}
        value=proposal if 'option_local_proposal' in sql else draft
        return dict(payload=wire(value),payload_hash=digest(value))
    with patch('src.options_service.proposals.row',row),patch('src.options_service.algorithm_selection.choice_metadata',AsyncMock(return_value={'source':'USER'})):
        result=await proposals.adopt(request.spec.basket_id,'proposal',AdoptProposal(expected_version=1,proposal_hash='a'*64,variant_id='T01'),'owner','adopt-next')
    assert result['spec']['plan_version']==old['plan_version']+1 and basket['plan']==old
    assert all('option_local_plan' not in call.args[0] and 'option_local_round' not in call.args[0] for call in session.execute.await_args_list)


@pytest.mark.asyncio
async def test_active_confirmation_still_rejects_before_review_or_plan_writes():
    proposals,request,session,basket,old=environment();repo=proposals.repository
    with patch('src.options_service.repository.row',AsyncMock(return_value={'round_id':'active'})):
        with pytest.raises(OptionDomainError,match='ROUND_ACTIVE'):
            await LocalOptionsRepository.confirm(repo,request.spec.basket_id,N(expected_version=1,model_dump=lambda **kw:{}),'owner','confirm')
    session.execute.assert_not_awaited()
