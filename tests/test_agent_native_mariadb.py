"""Actual same-DB/native-channel HTTP integration; native peer is synthetic."""
import asyncio
import json
import time
from copy import deepcopy
from datetime import datetime,timedelta,timezone
from pathlib import Path
from types import SimpleNamespace
import tempfile
import httpx
import pytest
from fastapi import FastAPI
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization
from ati_shared_sdk.common.product_grants import sign_grant,encode
from ati_shared_sdk.common.agent_session_grants import sign_peer
from ati_shared_sdk.common.http_security import get_current_user
from src.agent_sessions.repository import AgentRepository,AgentError
from src.agent_sessions.channel import AgentHub
from src.server.routes import agent
from src.server.websocket import WebSocketHub
from tests.mariadb_fixture import isolated_database


@pytest.mark.integration
def test_claude_prepared_identity_only_accepts_confirmation_from_owned_native_device():
    async def check():
        async with isolated_database() as db:
            repository=AgentRepository(db.session_factory());await repository.ensure_schema();await repository.ensure_schema()
            row=await repository.resolve('owner','claude-context','device','claude','writer')
            identity=row['id'];command=dict(method='session.create',params={})
            await repository.reserve('owner',identity,'writer','prepare',command)
            await repository.receipt('owner',identity,'prepare',command,dict(state='completed',result=dict(nativeSessionId=None,nativePrepared=True)),'writer')
            prepared=await repository.session('owner',identity)
            assert prepared['native_prepared'] and prepared['native_id'] is None
            frame=dict(owner='owner',sessionId=identity,sequence=1,payload=dict(method='thread/started',params=dict(thread=dict(id='native-claude-id-from-fixture',model='native-model-from-fixture',nativeConfirmed=True))))
            await repository.record_event('wrong-device',frame)
            assert (await repository.session('owner',identity))['native_id'] is None
            await repository.record_event('device',frame)
            confirmed=await repository.session('owner',identity)
            assert confirmed['native_id']=='native-claude-id-from-fixture' and confirmed['native_model']=='native-model-from-fixture'
            await repository.record_event('device',frame)
            assert len(await repository.events('owner',identity))==1
            changed=deepcopy(frame);changed['sequence']=2;changed['payload']['params']['thread']['id']='different-native-id'
            with pytest.raises(AgentError,match='AGENT_NATIVE_MAPPING_CHANGED'):await repository.record_event('device',changed)
            assert await repository.cursor('device')==1
            codex=await repository.resolve('owner','codex-context','device','codex','writer')
            await repository.reserve('owner',codex['id'],'writer','prepare',command)
            with pytest.raises(AgentError,match='AGENT_NATIVE_MAPPING_INVALID'):
                await repository.receipt('owner',codex['id'],'prepare',command,dict(state='completed',result=dict(nativeSessionId=None,nativePrepared=True)),'writer')
    asyncio.run(check())


class NativePeer:
    def __init__(self):self.closed=False;self.calls=[];self.queue=asyncio.Queue();self.approvals={}
    async def close(self):self.closed=True
    async def next_event(self):return await self.queue.get()
    async def call(self,method,params):
        self.calls.append((method,params))
        if method=='thread/start':return {'thread':{'id':'genuine-id-from-synthetic-peer'}}
        if method=='turn/start':return {'turn':{'id':'genuine-turn-from-synthetic-peer','status':'inProgress'}}
        if method=='thread/read':return {'thread':{'turns':[]}}
        return {}


@pytest.mark.integration
def test_http_native_mapping_real_channel_database_writer_fencing_and_recovery(monkeypatch):
    from worker_orchestrator.agent_session_store import SessionJournal
    from worker_orchestrator.agent_sessions import NativeSessionRuntime
    from worker_orchestrator.agent_session_channel import SessionChannel,stream_channel
    async def check():
        key=Ed25519PrivateKey.generate()
        private=encode(key.private_bytes(serialization.Encoding.Raw,serialization.PrivateFormat.Raw,serialization.NoEncryption()))
        public=encode(key.public_key().public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw))
        monkeypatch.setenv('ATI_PRODUCT_GRANT_PUBLIC_KEYS',json.dumps({'fixture':public}))
        monkeypatch.delenv('ATI_AGENT_SESSION_DEVICE_ID',raising=False)
        now=int(time.time())
        binding=dict(installationId='install',environmentId='environment',tenantId='tenant',userId='cloud-user',leaseId='lease',bindingGeneration='binding-generation')
        claims=dict(binding,iss='ati-cloud-platform',aud='ati-local-products',iat=now,nbf=now,exp=now+600,features={'copilot':True})
        grant=sign_grant(claims,private_key=private,key_id='fixture')
        async def certificate(challenge,actual):
            assert actual==binding
            return sign_peer(dict(iss='ati-cloud-platform',aud='ati-agent-session-peer',purpose='agent-session-v2',iat=now,nbf=now,exp=now+120,
                targetInstallationId='install',targetEnvironmentId='environment',targetBindingGeneration='binding-generation',tenantId='tenant',userId='cloud-user',
                agentInstallationId='local-device',agentEnvironmentId='local-environment',agentDeviceGeneration='device-generation',challenge=challenge),private_key=private,key_id='fixture')
        state=dict(install_id='install',environment_id='environment',license_state='active',runtime_lease=dict(tenant_id='tenant',user_id='cloud-user',cloud_lease_id='lease',binding_generation='binding-generation',license_status='active',product_grant=grant))
        async def snapshot(*args,**kwargs):return deepcopy(state)
        monkeypatch.setattr(agent,'load_request_license_snapshot',snapshot)
        monkeypatch.setattr('src.server.optional_products.load_request_license_snapshot',snapshot)
        native=NativePeer()
        async def start():return native
        async with isolated_database() as db:
            with tempfile.TemporaryDirectory(prefix='ati-native-',dir='/tmp') as directory:
                journal=SessionJournal(Path(directory)/'protocol.db')
                runtime=NativeSessionRuntime(journal,Path(directory)/'workspace',start_client=start)
                await runtime.start()
                channel=SessionChannel(runtime,certificate,lambda:{'fixture':public})
                socket_path=directory+'/native.sock'
                server=await asyncio.start_unix_server(lambda reader,writer:stream_channel(channel,reader,writer),path=socket_path,limit=512001)
                app=FastAPI();app.include_router(agent.router)
                app.state.websocket_hub=WebSocketHub()
                async def notify(identity):await app.state.websocket_hub.broadcast('agent.session.changed',{'sessionId':identity})
                hub=AgentHub(AgentRepository(db.session_factory()),unix_path=socket_path,notify=notify)
                app.state.agent_session_hub=hub
                async def provider():return SimpleNamespace(provider_type='local_agent',enabled=True,model='codex')
                app.state.ai_provider_service=SimpleNamespace(_store=SimpleNamespace(get=provider))
                user=SimpleNamespace(username='owner',roles=['admin'],expires_at=datetime.now(timezone.utc)+timedelta(minutes=10))
                app.dependency_overrides[get_current_user]=lambda:user
                try:
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://backend') as client:
                        caps=(await client.get('/agent/capabilities')).json()
                        assert caps['available'] and caps['deviceId']=='local-device' and caps['durableScheduler'] is False
                        writer='11111111-1111-1111-1111-111111111111'
                        other='22222222-2222-2222-2222-222222222222'
                        resolved=(await client.post('/agent/sessions/resolve',json=dict(contextKey='owned-copilot-session',writerId=writer))).json()
                        identity=resolved['id'];assert resolved['writerOwned'] and resolved['nativeSessionId'] is None
                        path='/agent/sessions/'+identity+'/commands'
                        async def command(method,request_id,params=None,who=writer,epoch=1):
                            return await client.post(path,json=dict(requestId=request_id,writerId=who,writerEpoch=epoch,method=method,params=params or {}))
                        created=await command('session.create','create:'+identity)
                        assert created.status_code==200,created.text
                        assert created.json()['session']['nativeSessionId']=='genuine-id-from-synthetic-peer'
                        assert (await command('session.create','create:'+identity)).json()['result']==created.json()['result']
                        assert len(native.calls)==1
                        denied=await command('turn.start','other-window',{'text':'must not execute'},who=other)
                        assert denied.status_code==409 and len(native.calls)==1
                        takeover=await command('writer.takeover','takeover',{'nextEpoch':2},who=other)
                        assert takeover.status_code==200 and takeover.json()['session']['writerOwned'] and takeover.json()['session']['writerEpoch']==2
                        assert (await command('turn.start','old-writer',{'text':'must not execute'})).status_code==409
                        turn=await command('turn.start','native-turn',{'text':'Synthetic user message'},who=other,epoch=2)
                        assert turn.json()['result']['nativeTurnId']=='genuine-turn-from-synthetic-peer'
                        pushed=asyncio.Event()
                        def observed(topic,payload):
                            if topic=='agent.session.changed' and payload['sessionId']==identity:pushed.set()
                        app.state.websocket_hub.add_broadcast_listener(observed)
                        await native.queue.put(dict(method='item/agentMessage/delta',params=dict(threadId='genuine-id-from-synthetic-peer',delta='Visible native response')))
                        await asyncio.wait_for(pushed.wait(),3)
                        history=(await client.get('/agent/sessions/'+identity+'/history')).json()
                        assert history['items'][0]['payload']['params']['delta']=='Visible native response'
                        assert await hub.repository.cursor(hub.local.device)>0
                        user.username='another-owner'
                        assert (await client.get('/agent/sessions/'+identity+'/history')).status_code==404
                        user.username='owner'
                        state['runtime_lease']['license_status']='revoked'
                        assert (await command('turn.start','revoked',{'text':'must not execute'},who=other,epoch=2)).status_code==403
                        assert (await client.get('/agent/sessions/'+identity+'/history')).json()==history
                finally:
                    await hub.close();server.close();await server.wait_closed()
                    await runtime.close();await asyncio.gather(*channel.inflight,return_exceptions=True);journal.close()
    asyncio.run(check())
