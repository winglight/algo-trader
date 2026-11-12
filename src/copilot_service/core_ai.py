"""Authenticated, one-shot core inference; no fallback or automatic retries."""
from __future__ import annotations
import httpx
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth


class CoreAiClient:
    def __init__(self, resolve_url, *, tokens: str, transport=None):
        self.resolve_url = resolve_url
        self.token = OptionServiceAuth.from_json(tokens).outbound_token('copilot')
        if not self.token:
            raise ValueError('COPILOT_SERVICE_CREDENTIAL_REQUIRED')
        self.transport = transport

    async def complete(self, *, prompt, request_id, response_schema, purpose="copilot.strategy-generation",expected_binding=None):
        result=await self.complete_with_receipt(prompt=prompt,request_id=request_id,response_schema=response_schema,purpose=purpose,expected_binding=expected_binding)
        return result['output']

    async def complete_with_receipt(self, *, prompt, request_id, response_schema, purpose="copilot.assessment",expected_binding=None):
        base = await self.resolve_url()
        if not base:
            raise ValueError('CORE_AI_UNAVAILABLE')
        async with httpx.AsyncClient(base_url=base, transport=self.transport, timeout=300, trust_env=False) as client:
            response = await client.post('/internal/ai/inference',
                headers={'Authorization': 'Bearer ' + self.token},
                json={'productBinding':expected_binding,'module': purpose, 'request_id': request_id,
                      'variables': {'_renderedPrompt': prompt}})
            response.raise_for_status()
            result = response.json()
        if not result.get('ok') or not isinstance(result.get('json'), dict):
            raise ValueError('COPILOT_INFERENCE_FAILED')
        return dict(output=result['json'],providerVersion=result.get('providerVersion'),providerRevision=result.get('providerRevision'),model=result.get('model'))
