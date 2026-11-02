"""Authenticated native stream diagnostics are a no-input, read-only operation."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from src.server.routes import broker_accounts


spec = importlib.util.spec_from_file_location('stream_broker_mcp_test',
    Path(__file__).parents[2] / 'scripts/run/mcp/broker_tools.py')
broker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(broker)


@pytest.mark.asyncio
async def test_mcp_reads_only_the_original_authenticated_gateway_route():
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={'schema': 'broker.option-stream-diagnostics/v1'})
    async with httpx.AsyncClient(base_url='http://gateway', transport=httpx.MockTransport(handler)) as client:
        result = await broker.call(client, 'local_broker_stream_diagnostics', {})
    assert [(r.method, r.url.path) for r in requests] == [('GET', '/runtime/broker-stream-diagnostics')]
    assert result['structuredContent']['data']['schema'] == 'broker.option-stream-diagnostics/v1'
    definition = broker.BY_NAME['local_broker_stream_diagnostics']
    assert definition['annotations']['readOnlyHint'] and not definition['annotations']['destructiveHint']
    for extra in ({'api_key': 'private'}, {'feed': 'opra'}, {'connect': True}):
        with pytest.raises(ValueError):
            broker.checked_arguments('local_broker_stream_diagnostics', extra)


@pytest.mark.asyncio
async def test_gateway_returns_only_specific_diagnostic_and_requires_admin(monkeypatch):
    evidence = {'schema': 'broker.option-stream-diagnostics/v1', 'streams': []}
    proxy = AsyncMock(return_value=(200, {'option_stream_diagnostics': evidence,
        'diagnostics': {'secret': 'not-for-export'}, 'reconnect_reason': 'private'}, {}))
    monkeypatch.setattr(broker_accounts, '_proxy', proxy)
    request = N()
    assert await broker_accounts.broker_stream_diagnostics(request, N(roles=['admin'])) is evidence
    proxy.assert_awaited_once_with(request, 'GET', '/broker/connection?include_option_stream_identity=true')
    proxy.reset_mock()
    with pytest.raises(HTTPException) as error:
        await broker_accounts.broker_stream_diagnostics(request, N(roles=[]))
    assert error.value.status_code == 403
    proxy.assert_not_awaited()


@pytest.mark.asyncio
async def test_older_runner_returns_unavailable_without_generic_configuration(monkeypatch):
    monkeypatch.setattr(broker_accounts, '_proxy', AsyncMock(return_value=(200, {'diagnostics': {'key': 'private'}}, {})))
    with pytest.raises(HTTPException) as error:
        await broker_accounts.broker_stream_diagnostics(N(), N(roles=['admin']))
    assert error.value.status_code == 503 and 'private' not in str(error.value)
