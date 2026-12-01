"""Authenticated, one-shot core inference; no fallback or automatic retries."""
from __future__ import annotations
import httpx
from .failures import failure_code, KNOWN
from .repository import CopilotError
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
            raise CopilotError('COPILOT_AI_UNAVAILABLE', 503)
        async with httpx.AsyncClient(base_url=base, transport=self.transport, timeout=300, trust_env=False) as client:
            try:
                response = await client.post('/internal/ai/inference',
                    headers={'Authorization': 'Bearer ' + self.token},
                    json={'productBinding':expected_binding,'module': purpose, 'request_id': request_id,
                          'variables': {'_renderedPrompt': prompt}})
                response.raise_for_status()
                result = response.json()
            except httpx.HTTPError as error:
                if isinstance(error, httpx.HTTPStatusError):
                    try:
                        detail = error.response.json().get('detail')
                        code = detail.get('code') if isinstance(detail, dict) else None
                    except (ValueError, AttributeError):
                        code = None
                    if isinstance(code, str) and code in KNOWN:
                        raise CopilotError(code, error.response.status_code) from None
                raise CopilotError(failure_code(error), 502) from None
            except ValueError:
                raise CopilotError('COPILOT_OUTPUT_INVALID', 502) from None
        if not isinstance(result, dict):
            raise CopilotError('COPILOT_OUTPUT_INVALID', 502)
        if not result.get('ok') or not isinstance(result.get('json'), dict):
            code = result.get('error')
            if code == 'AGENT_OUTCOME_UNKNOWN':
                raise CopilotError('COPILOT_AGENT_CONNECTION_INTERRUPTED', 502)
            allowed = KNOWN | {'COPILOT_AI_TIMEOUT', 'COPILOT_AI_CONNECTION_FAILED',
                'COPILOT_AI_AUTH_FAILED', 'COPILOT_AI_RATE_LIMITED', 'COPILOT_AI_CONFIG_INVALID',
                'COPILOT_AI_UNAVAILABLE', 'COPILOT_AI_DISABLED', 'COPILOT_REQUEST_FAILED'}
            raise CopilotError(code if isinstance(code, str) and code in allowed else
                               'COPILOT_OUTPUT_INVALID' if result.get('ok') else 'COPILOT_REQUEST_FAILED', 502)
        return dict(output=result['json'],providerVersion=result.get('providerVersion'),providerRevision=result.get('providerRevision'),model=result.get('model'), usage=result.get('usage'), durationMs=result.get('duration_ms'))
