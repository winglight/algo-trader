import asyncio
import json
import sys

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from src.strategy_spec_service import local_agent_bridge as bridge
from src.strategy_spec_service.local_llm import LocalLlmProviderWrite, LocalLlmService, LocalLlmProviderConfig

TOKEN = 'fixture-token-for-local-agent-bridge'


@pytest.mark.parametrize('agent', ['codex', 'claude'])
@pytest.mark.asyncio
async def test_provider_to_authenticated_bridge_returns_json(agent, monkeypatch):
    received = []
    async def runner(model, messages):
        received.append((model, messages))
        return '{"status":"ok"}'
    app = bridge.create_app(secret=TOKEN, runner=runner)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: real_client(
        transport=httpx.ASGITransport(app=app), **kwargs))
    config = LocalLlmProviderConfig('local_agent', 'Local Agent', 'http://bridge', agent, TOKEN, True, 30)
    class Store:
        async def get(self): return config
    service = LocalLlmService(Store())
    result = await service.test_provider()
    assert result['ok'] is True
    assert result['model'] == agent
    assert received[0][0] == agent
    assert len(received[0][1]) == 2
    assert TOKEN not in str(result)


def test_bridge_rejects_unauthorized_and_unrecognized_commands():
    client = TestClient(bridge.create_app(secret=TOKEN))
    payload = {'model':'codex','messages':[{'role':'user','content':'{}'}]}
    assert client.post('/v1/chat/completions', json=payload).status_code == 401
    payload['model'] = 'sh -c dangerous'
    assert client.post('/v1/chat/completions', json=payload,headers={'Authorization':'Bearer '+TOKEN}).status_code == 422
    with pytest.raises(RuntimeError): bridge.create_app(secret='')
    with pytest.raises(ValidationError): LocalLlmProviderWrite(providerType='web_ai')
    with pytest.raises(ValidationError): LocalLlmProviderWrite(providerType='local_agent',model='unknown')


def test_cli_contracts_disable_tools_and_keep_prompts_out_of_arguments(monkeypatch):
    monkeypatch.setattr(bridge.shutil, 'which', lambda agent: '/bin/'+agent)
    codex = bridge.agent_command('codex')
    assert '--ignore-user-config' in codex and '--ephemeral' in codex
    assert codex[codex.index('--enable')+1] == 'respect_system_proxy'
    assert codex[codex.index('--sandbox')+1] == 'read-only'
    assert 'shell_tool' in codex and 'unified_exec' in codex
    disabled = {codex[index + 1] for index, argument in enumerate(codex) if argument == '--disable'}
    assert {'apps', 'plugins', 'hooks', 'computer_use', 'browser_use', 'multi_agent'} <= disabled
    assert 'web_search="disabled"' in codex
    claude = bridge.agent_command('claude')
    assert claude[claude.index('--tools')+1] == ''
    assert '--strict-mcp-config' in claude and '--no-session-persistence' in claude
    monkeypatch.setattr(bridge.shutil,'which',lambda _:None)
    with pytest.raises(bridge.AgentFailure,match='LOCAL_AGENT_NOT_INSTALLED'): bridge.agent_command('claude')


@pytest.mark.asyncio
@pytest.mark.parametrize('agent', ['codex', 'claude'])
async def test_real_subprocess_stdin_and_output_parsing(agent, monkeypatch):
    result = {'type':'item.completed','item':{'type':'agent_message','text':'{"status":"ok"}'}} if agent=='codex' else {'result':'{"status":"ok"}','is_error':False}
    program = 'import sys,json; messages=sys.stdin.read(); assert "hello" in messages; print('+repr(json.dumps(result))+')'
    monkeypatch.setattr(bridge,'agent_command',lambda _: [sys.executable,'-c',program])
    assert await bridge.run_agent(agent,[bridge.ChatMessage(role='user',content='hello')]) == '{"status":"ok"}'


@pytest.mark.asyncio
async def test_timeout_and_exit_errors_do_not_expose_stderr(monkeypatch):
    monkeypatch.setattr(bridge,'agent_command',lambda _: [sys.executable,'-c','import time;time.sleep(5)'])
    with pytest.raises(bridge.AgentFailure, match='LOCAL_AGENT_TIMEOUT'):
        await bridge.run_agent('codex',[bridge.ChatMessage(role='user',content='hello')],timeout=.05)
    monkeypatch.setattr(bridge,'agent_command',lambda _: [sys.executable,'-c','import sys;sys.stderr.write("secret-token");sys.exit(2)'])
    with pytest.raises(bridge.AgentFailure) as failure:
        await bridge.run_agent('codex',[bridge.ChatMessage(role='user',content='hello')])
    assert 'EXIT_FAILED' in str(failure.value) and 'secret-token' not in str(failure.value)


@pytest.mark.asyncio
async def test_oversized_output_is_stopped_and_malformed_output_rejected(monkeypatch):
    monkeypatch.setattr(bridge,'MAX_OUTPUT',32)
    monkeypatch.setattr(bridge,'agent_command',lambda _: [sys.executable,'-c','print("x"*1000)'])
    with pytest.raises(bridge.AgentFailure,match='OUTPUT_TOO_LARGE'):
        await bridge.run_agent('codex',[bridge.ChatMessage(role='user',content='hello')])
    with pytest.raises(bridge.AgentFailure,match='INVALID_RESPONSE'): bridge.agent_text('claude',b'not json')
    with pytest.raises(bridge.AgentFailure,match='REQUEST_FAILED'): bridge.agent_text('codex',b'{"type":"turn.failed"}')
