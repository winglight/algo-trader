import asyncio
import json
from src.copilot_service.generation import GenerationRequest, StrategyGenerator


def workflow():
    return dict(name='Review only', entryWorkflow=False, nodes=[dict(
        nodeId='bars', type='input.market_bars', title='Bars', config=dict(symbol='AAPL', timeframe='1d'))], outputNodeId='bars')


def test_generation_repairs_using_local_schema_and_never_executes_workflow():
    calls = []
    async def complete(**kwargs):
        calls.append(kwargs)
        return {'nodes': [{'type': 'does.not.exist'}]} if len(calls) == 1 else workflow()
    generator = StrategyGenerator(complete)
    result = asyncio.run(generator.generate(GenerationRequest(goal='保存一个行情分析草稿，不交易'), request_id='request'))
    assert len(calls) == 2
    assert result['state'] == 'valid_candidate'
    assert result['executionAuthority'] is False and result['executionReady'] is False
    assert result['workflow']['status'] == 'draft'
    assert result['workflow']['workflowId'].startswith('copilot_')
    repair = json.loads(calls[1]['prompt'])
    assert repair['validationIssues'] and repair['previousCandidate']
    assert result['artifactHash'] and result['contractHash']


def test_unsupported_code_cannot_bypass_validation_or_cause_unbounded_repairs():
    calls = []
    async def complete(**kwargs):
        calls.append(kwargs)
        value = workflow()
        value['nodes'][0]['type'] = 'decision.coded_signal'
        return value
    result = asyncio.run(StrategyGenerator(complete).generate(GenerationRequest(goal='unsupported code', max_repairs=1), request_id='request'))
    assert len(calls) == 2
    assert result['state'] == 'invalid_candidate'
    assert any('code generation' in issue['message'] for issue in result['attempts'][-1]['issues'])


def test_model_reported_capability_gap_saves_a_blocked_draft_without_retrying():
    calls = []
    async def complete(**kwargs):
        calls.append(kwargs)
        return dict(workflow(), metadata=dict(candidateStatus='BLOCKED', validationIssues=[
            dict(severity='error', path='outputContract', message='Pending breakout lifecycle unavailable.')
        ]))

    result = asyncio.run(StrategyGenerator(complete).generate(
        GenerationRequest(goal='Generate a pending breakout strategy'), request_id='blocked'))
    assert len(calls) == 1
    assert result['state'] == 'invalid_candidate'
    assert not result.get('adoptionEligible')
    assert any(issue.get('code') == 'strategy_rules_unsupported' for issue in result['attempts'][0]['issues'])
    assert result['workflow']['metadata']['validationIssues'][0]['message'] == 'Pending breakout lifecycle unavailable.'


def test_generator_integrates_with_authenticated_core_inference():
    import httpx
    from src.copilot_service.core_ai import CoreAiClient
    requests = []
    def response(request):
        requests.append(request)
        assert request.url.path == '/internal/ai/inference'
        assert request.headers['authorization'] == 'Bearer ' + 'c' * 32
        body = json.loads(request.content)
        assert body['module'] == 'copilot.strategy-generation'
        return httpx.Response(200, json={'ok': True, 'json': workflow()})
    async def resolve():
        return 'http://core'
    ai = CoreAiClient(resolve, tokens=json.dumps({'copilot': 'c' * 32}), transport=httpx.MockTransport(response))
    result = asyncio.run(StrategyGenerator(ai.complete).generate(GenerationRequest(goal='analysis candidate'), request_id='req'))
    assert result['state'] == 'valid_candidate'
    assert len(requests) == 1


def test_generation_prompt_includes_executable_runtime_contracts():
    from ati_shared_sdk.common.risk_ee_spec import (
        build_strategy_risk_overlay_v3_json_schema,
        build_strategy_exit_lifecycle_v3_json_schema,
    )
    calls = []
    async def complete(**kwargs):
        calls.append(kwargs)
        return workflow()
    asyncio.run(StrategyGenerator(complete).generate(
        GenerationRequest(goal='Analysis draft'), request_id='runtime-contract'))
    contract = json.loads(calls[0]['prompt'])['contract']
    assert contract['runtimeSpecSchemas']['riskSpec'] == build_strategy_risk_overlay_v3_json_schema()
    exit_schema = contract['runtimeSpecSchemas']['eeSpec']
    assert exit_schema == build_strategy_exit_lifecycle_v3_json_schema()
    assert 'hard_stop.atr_multiple' in exit_schema['properties']['rules']['items']['properties']['semantic']['enum']
    assert len(calls[0]['prompt'].encode()) < 256000
