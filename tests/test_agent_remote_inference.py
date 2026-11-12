import asyncio
from types import SimpleNamespace

from src.agent_sessions.channel import AgentConnection
from src.ai_provider.provider import LocalLlmProviderConfig, LocalLlmService


def test_provider_delivers_pinned_binding_and_messages_to_selected_remote_agent(monkeypatch):
    monkeypatch.setenv('ATI_LOCAL_AGENT_SOCKET','/nonexistent/fixture-agent.sock')
    async def check():
        provider=LocalLlmProviderConfig('local_agent','Codex','local-agent://installed','codex','',True,120)
        calls=[]
        binding={'installationId':'fixture-installation'}
        async def infer(config,messages,expected):
            calls.append((config,messages,expected));return '{"answer":"fixture"}'
        service=LocalLlmService(SimpleNamespace(),native_completion=infer)
        result=await service.run(module='copilot.chat',variables={'_renderedPrompt':'user message'},_provider=provider,_binding=binding)
        assert result.ok and result.json_payload=={'answer':'fixture'}
        assert len(calls)==1 and calls[0][0] is provider and calls[0][2] is binding
        assert calls[0][1][-1]=={'role':'user','content':'user message'}
    asyncio.run(check())


def test_remote_inference_receipt_does_not_enter_native_command_or_event_storage():
    async def check():
        incoming=asyncio.Queue();sent=[]
        async def send(packet):
            sent.append(packet)
            await incoming.put(dict(type='inference.result',id=packet['id'],result={'text':'{"ok":true}'}))
        async def close():pass
        connection=AgentConnection(object(),incoming.get,send,close,
            {'agentInstallationId':'fixture','agentDeviceGeneration':'generation','targetInstallationId':'target'},
            {'provider':'codex','passiveInference':True})
        connection.reader=asyncio.create_task(connection._read())
        try:
            assert await connection.inference([{'role':'user','content':'fixture'}],10)=={'text':'{"ok":true}'}
            assert len(sent)==1 and sent[0]['type']=='inference'
            assert not connection.pending and not connection.inference_pending
        finally:await connection.close()
    asyncio.run(check())
