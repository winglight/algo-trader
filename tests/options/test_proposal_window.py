"""Original comparison time must not grant longer execution quote validity."""
from datetime import datetime,timedelta,timezone
import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.canonical import utc_string
from src.options_service.proposals import check_quote_proposal_window


def test_original_quote_comparison_can_be_selected_after_three_seconds():
    start=datetime(2026,10,13,13,30,tzinfo=timezone.utc)
    proposal={'valuation_at':utc_string(start),'target_at':None,
        'market_evidence':{'expires_at':utc_string(start+timedelta(seconds=3))}}
    retained=proposal['market_evidence'].copy()
    check_quote_proposal_window(proposal,start+timedelta(seconds=10))
    with pytest.raises(OptionDomainError,match='generate another proposal'):
        check_quote_proposal_window(proposal,start+timedelta(seconds=60))
    assert proposal['market_evidence']==retained


@pytest.mark.asyncio
async def test_quote_refresh_with_missing_quotes_returns_unavailable_t01():
    """A transient empty snapshot must keep the comparison usable, not raise 500."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace as N
    from unittest.mock import AsyncMock, Mock, patch
    from tests.options.test_workspace_estimate_proof import saved
    from ati_shared_sdk.common.options.canonical import digest
    from ati_shared_sdk.common.options.models import CreateProposal
    from src.options_service.proposals import LocalProposalService

    from src.options_service.plan_binding import plan_spec
    runtime=saved().spec
    draft=saved().model_dump(mode='json')
    draft['spec']=plan_spec(runtime).model_dump(mode='json')
    now=datetime(2026,10,5,14,tzinfo=timezone.utc)
    session=N(execute=AsyncMock())
    @asynccontextmanager
    async def sessions():
        yield session
    repo=N(sessions=sessions,basket=AsyncMock(return_value={'plan_version':0}),
        previous=AsyncMock(return_value=None),version=Mock(),now=AsyncMock(return_value=now),
        operation_id=lambda *args:'missing-quotes-comparison',receipt=AsyncMock())
    market=N(snapshot=AsyncMock(return_value=N(quotes=[],quality_reasons=['QUOTE_MISSING'],
        executable=False,expires_at=utc_string(now),execution_shape=None,feed='test-native',
        snapshot_hash='a'*64,model_dump=lambda **kwargs:{})))
    service=N(repository=repo,guard=N(guard=AsyncMock()),
        check_plan_source=AsyncMock(return_value={'origin':{'selection':{}}}))
    proposer=LocalProposalService(service,market=market,feed='test-native')
    request=CreateProposal(expected_version=1,groups=1,template_pins=[],target_at=None)
    binding=AsyncMock(return_value=runtime)
    with patch('src.options_service.plan_binding.bind_execution_plan',binding), patch('src.options_service.proposals.row',AsyncMock(return_value={
            'payload':__import__('json').dumps(draft),'payload_hash':digest(draft)})):
        result=await proposer.generate(draft['spec']['basket_id'],request,'owner','refresh')
    t01=next(item for item in result['variants'] if item['variant_id']=='T01')
    assert not t01['available'] and t01['spec'] is None
    assert t01['price_layers']==[] and 'QUOTE_NOT_EXECUTABLE' in t01['reason_codes']
    repo.receipt.assert_awaited_once()
    binding.assert_awaited_once_with(service,draft['spec'])
    market.snapshot.assert_awaited_once()
