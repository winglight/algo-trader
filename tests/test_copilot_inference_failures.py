"""Failure causes survive both inference hops without leaking provider payloads."""
import asyncio
import httpx
import pytest
from src.copilot_service.core_ai import CoreAiClient
from src.copilot_service.repository import CopilotError
from src.copilot_service.failures import failure_code
from src.ai_provider.provider import LocalLlmService, LocalLlmProviderConfig
from types import SimpleNamespace


@pytest.mark.parametrize('payload,code', [
    ({'ok': False, 'error': 'AGENT_OUTCOME_UNKNOWN'}, 'COPILOT_AGENT_CONNECTION_INTERRUPTED'),
    ({'ok': False, 'error': 'LOCAL_AGENT_TIMEOUT'}, 'LOCAL_AGENT_TIMEOUT'),
    ({'ok': False, 'error': 'LOCAL_AGENT_BUSY'}, 'LOCAL_AGENT_BUSY'),
    ({'ok': False, 'error': 'secret=https://credential@example.invalid'}, 'COPILOT_REQUEST_FAILED'),
    ({'ok': True, 'json': None}, 'COPILOT_OUTPUT_INVALID'),
    ([], 'COPILOT_OUTPUT_INVALID'),
])
def test_inference_failure_is_typed_and_safe(payload, code):
    async def check():
        async def url(): return 'http://core'
        calls=[]
        def respond(request):
            calls.append(request)
            return httpx.Response(200, json=payload)
        ai=CoreAiClient(url,tokens='{"copilot":"'+'c'*32+'"}',transport=httpx.MockTransport(respond))
        with pytest.raises(CopilotError) as caught:
            await ai.complete(prompt='fixture',request_id='request',response_schema={})
        assert caught.value.code == code
        assert len(calls) == 1, 'Provider failures must never replay inference'
    asyncio.run(check())


@pytest.mark.parametrize('status,code', [(401,'COPILOT_AI_AUTH_FAILED'),(429,'COPILOT_AI_RATE_LIMITED'),
    (404,'COPILOT_AI_CONFIG_INVALID'),(503,'COPILOT_AI_UNAVAILABLE')])
def test_http_status_has_actionable_classification(status,code):
    response=httpx.Response(status,request=httpx.Request('POST','https://secret.invalid'))
    assert failure_code(httpx.HTTPStatusError('private body',request=response.request,response=response))==code


def test_provider_preserves_native_error_code_and_redacts_unknown_errors():
    async def check():
        provider=LocalLlmProviderConfig('local_agent','Codex','local-agent://installed','codex','',True,120,
            agent_session_device_id='device')
        for message,code in [('LOCAL_AGENT_TIMEOUT','LOCAL_AGENT_TIMEOUT'),
                             ('private credential text','COPILOT_REQUEST_FAILED')]:
            async def infer(*args): raise RuntimeError(message)
            result=await LocalLlmService(SimpleNamespace(),native_completion=infer).run(
                module='copilot.chat',variables={},_provider=provider,_binding={})
            assert not result.ok and result.error==code
    asyncio.run(check())
