from contextlib import asynccontextmanager
import json
from copy import deepcopy
from datetime import datetime,timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock,patch
import pytest
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.plan_profiles import execution_algorithm,profile_pin,require_execution_algorithm
from src.options_service.algorithm_selection import algorithm_options,recommend_algorithm,RecommendAlgorithm,choice_metadata
from src.options_service.service import LocalOptionsService
from src.options_service.plan_preparation import review_preparation
from tests.options.test_workspace_estimate_proof import saved


def service():
    draft=saved().model_dump(mode='json')
    @asynccontextmanager
    async def sessions():yield N(execute=AsyncMock())
    current=dict(resource_version=4,draft=draft,plan=None,origin=dict(selection=dict(content_hash='a'*64,structure='CALL_DEBIT_VERTICAL')))
    repo=N(sessions=sessions,read=AsyncMock(return_value=current),now=AsyncMock(return_value=datetime(2026,10,5,13,tzinfo=timezone.utc)),
        basket=AsyncMock(return_value={'resource_version':4}),previous=AsyncMock(return_value=None),receipt=AsyncMock(),version=lambda *_:None,
        operation_id=lambda *_:'advice-id')
    return N(repository=repo,algorithm_advisor=AsyncMock(return_value=dict(candidate_id='T09',rationale='明确日内截止，使用原生固定止损和时间退出。')))


def test_empty_or_label_only_algorithm_is_not_executable_but_history_is_readable():
    for spec in (dict(template_pins=[]),dict(template_pins=[],plan_profile='T09'),dict(template_pins=[dict(kind='RISK',template_id='risk')])):
        assert not execution_algorithm(spec)['selected']
        with pytest.raises(OptionDomainError,match='ALGORITHM_SELECTION_REQUIRED'):require_execution_algorithm(spec)
    assert execution_algorithm(dict(plan_profile='T09',template_pins=[profile_pin('T09')]))['selected']


@pytest.mark.asyncio
async def test_direct_review_and_premarket_preparation_cannot_bypass_selection():
    spec=saved().spec.model_copy(update=dict(template_pins=[]))
    fake=N(check_plan_source=AsyncMock(),risk=N(evaluate=AsyncMock(),review_preparation=AsyncMock()))
    with pytest.raises(OptionDomainError,match='ALGORITHM_SELECTION_REQUIRED'):
        await LocalOptionsService.review(fake,N(spec=spec),'owner','key')
    s=service();fake.repository=s.repository
    req=N(spec=spec,model_dump=lambda **_:dict(spec=spec.model_dump(mode='json')))
    with pytest.raises(OptionDomainError,match='ALGORITHM_SELECTION_REQUIRED'):
        await review_preparation(fake,req,'owner','key')
    fake.risk.evaluate.assert_not_awaited();fake.risk.review_preparation.assert_not_awaited()


@pytest.mark.asyncio
async def test_hosted_and_external_ai_choose_only_current_available_candidates_without_trading():
    s=service();packet=await algorithm_options(s,'basket','owner')
    assert next(c for c in packet['candidates'] if c['candidate_id']=='T09')['available']
    request=RecommendAlgorithm(expected_version=4,packet_hash=packet['packet_hash'])
    advice=await recommend_algorithm(s,'basket',request,'owner','hosted')
    assert advice['source']=='HOSTED_AI' and not advice['execution_authority']
    assert advice['candidate_id']=='T09'
    external=request.model_copy(update=dict(candidate_id='T09',rationale='MCP 复核后的明确选择'))
    assert (await recommend_algorithm(s,'basket',external,'owner','external'))['source']=='EXTERNAL_AI'
    assert s.algorithm_advisor.await_count==1
    assert not hasattr(s,'start') and not hasattr(s,'confirm')
    with pytest.raises(OptionDomainError,match='ALGORITHM_ADVICE_INVALID'):
        await recommend_algorithm(s,'basket',external.model_copy(update=dict(candidate_id='CUSTOM')),'owner','invalid')
    with pytest.raises(OptionDomainError,match='ALGORITHM_INPUT_CHANGED'):
        await recommend_algorithm(s,'basket',external.model_copy(update=dict(packet_hash='b'*64)),'owner','changed')


@pytest.mark.asyncio
async def test_advice_failure_and_stale_proposals_never_fall_back_to_fake_ai_choice():
    s=service();packet=await algorithm_options(s,'basket','owner');s.algorithm_advisor=None
    with pytest.raises(OptionDomainError,match='AI_PROVIDER_UNAVAILABLE'):
        await recommend_algorithm(s,'basket',RecommendAlgorithm(expected_version=4,packet_hash=packet['packet_hash']),'owner','no-ai')
    s.proposals=N(get=AsyncMock(return_value=dict(basket_id='basket',resource_version=4,basket_hash=digest((await s.repository.read())['draft']),valuation_at='2026-10-04T13:00:00Z',target_at=None,
        variants=[dict(variant_id='T01',available=True,spec={},reason_codes=[]),dict(variant_id='CUSTOM',available=True)])))
    packet=await algorithm_options(s,'basket','owner','proposal')
    assert len(packet['candidates'])==1 and not packet['candidates'][0]['available']
    assert 'PROPOSAL_STALE' in packet['candidates'][0]['reason_codes']


@pytest.mark.asyncio
async def test_advice_owner_version_and_selected_candidate_are_bound_to_adoption():
    s=service();advice=dict(resource_version=4,candidate_id='T09',proposal_id=None,source='EXTERNAL_AI',rationale='specific terms')
    retained=dict(receipt=json.dumps(advice),receipt_hash=digest(advice))
    with patch('src.options_service.algorithm_selection.row',AsyncMock(return_value=retained)):
        assert (await choice_metadata(s.repository,'basket','owner',4,'T09','advice-id'))['source']=='EXTERNAL_AI'
        with pytest.raises(OptionDomainError,match='ALGORITHM_ADVICE_CHANGED'):
            await choice_metadata(s.repository,'basket','owner',5,'T09','advice-id')
        with pytest.raises(OptionDomainError,match='ALGORITHM_ADVICE_CHANGED'):
            await choice_metadata(s.repository,'basket','owner',4,'T07','advice-id')


@pytest.mark.asyncio
async def test_confirm_and_both_enable_paths_reject_an_empty_algorithm_before_financial_writes():
    from src.options_service.repository import LocalOptionsRepository,wire
    from src.options_service.grants import DailyGrantRepository
    from ati_shared_sdk.common.options.contract import content_hash
    spec=saved().spec.model_dump(mode='json');spec['template_pins']=[]
    sql=N(execute=AsyncMock())
    @asynccontextmanager
    async def sessions():yield sql
    now=datetime(2026,10,5,13,tzinfo=timezone.utc)
    repo=N(sessions=sessions,basket=AsyncMock(return_value=dict(current_plan_id='plan',plan_version=0,resource_version=1)),previous=AsyncMock(return_value=None),version=lambda *_:None,now=AsyncMock(return_value=now))
    request=N(expected_version=1,review_id='r',review_hash='a'*64,model_dump=lambda **_:dict(expected_version=1))
    review=dict(review_hash='a'*64,request=dict(expected_version=1,spec=spec),decision=dict(allowed=True,evidence=dict(expires_at='2026-10-05T15:00:00Z',market=dict(snapshot_hash='b'*64,quotes=[dict(as_of='2026-10-05T13:00:00Z')]))))
    with patch('src.options_service.repository.row',AsyncMock(side_effect=[None,dict(receipt=wire(review),receipt_hash=digest(review))])):
        with pytest.raises(OptionDomainError,match='ALGORITHM_SELECTION_REQUIRED'):
            await LocalOptionsRepository.confirm(repo,'basket',request,'owner','key')
    plan=dict(plan_id='plan',basket_id=spec['basket_id'],version=spec['plan_version'],spec=spec,content_hash='0'*64,resource_version=1,status='CONFIRMED')
    plan['content_hash']=content_hash('LegacyPlanVersion',plan)
    record=dict(payload=wire(plan),payload_hash=digest(plan))
    with patch('src.options_service.repository.row',AsyncMock(return_value=record)):
        with pytest.raises(OptionDomainError,match='ALGORITHM_SELECTION_REQUIRED'):
            await LocalOptionsRepository.start(repo,'basket',request,'owner','key',execution_spec=spec)
    with patch('src.options_service.grants.row',AsyncMock(return_value=record)):
        with pytest.raises(OptionDomainError,match='ALGORITHM_SELECTION_REQUIRED'):
            await DailyGrantRepository(repo).approve('basket',request,'owner','key')
    sql.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_local_ai_provider_failure_is_not_swallowed_as_a_network_error():
    from src.options_service.algorithm_selection import run_local_ai
    import httpx
    @asynccontextmanager
    async def client(**_):
        yield N(post=AsyncMock(return_value=httpx.Response(200,json=dict(ok=False,error='Local LLM provider returned no content'),request=httpx.Request('POST','http://local/spec/llm/provider/run'))))
    with patch('src.options_service.algorithm_selection.httpx.AsyncClient',client):
        with pytest.raises(OptionDomainError,match='AI_GENERATION_FAILED.*正文'):
            await run_local_ai('http://local','test','bounded fixture','key')
