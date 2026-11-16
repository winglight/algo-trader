"""Real TLS WebSockets + MariaDB + connector journal, synthetic native model."""
import asyncio
from datetime import datetime,timedelta,timezone
import ipaddress
import json
from pathlib import Path
import socket
import ssl
import tempfile
import time
import pytest
from fastapi import FastAPI
from cryptography import x509
from cryptography.x509.oid import NameOID
from cryptography.hazmat.primitives.asymmetric import rsa,ed25519
from cryptography.hazmat.primitives import hashes,serialization
from ati_shared_sdk.common.product_grants import encode,sign_grant
from ati_shared_sdk.common.agent_session_grants import sign_peer
from src.agent_sessions.repository import AgentRepository,AgentError
from src.agent_sessions.channel import AgentHub
from tests.mariadb_fixture import isolated_database
from tests.test_agent_native_mariadb import NativePeer


@pytest.mark.integration
def test_reverse_wss_resumes_same_native_session_replays_lost_tail_without_repeating_turn(monkeypatch):
    import uvicorn,websockets
    from worker_orchestrator.agent_session_store import SessionJournal
    from worker_orchestrator.agent_sessions import NativeSessionRuntime
    from worker_orchestrator.agent_session_channel import SessionChannel,reverse_channel
    async def check():
        key=ed25519.Ed25519PrivateKey.generate()
        private=encode(key.private_bytes(serialization.Encoding.Raw,serialization.PrivateFormat.Raw,serialization.NoEncryption()))
        public=encode(key.public_key().public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw))
        monkeypatch.setenv('ATI_PRODUCT_GRANT_PUBLIC_KEYS',json.dumps({'fixture':public}))
        monkeypatch.setenv('ATI_AGENT_SESSION_DEVICE_ID','local-device')
        binding=dict(installationId='remote-backend',environmentId='remote-env',bindingGeneration='remote-generation',tenantId='tenant',userId='owner',leaseId='lease')
        now=int(time.time())
        grant=sign_grant(dict(binding,iss='ati-cloud-platform',aud='ati-local-products',iat=now,nbf=now,exp=now+600,features={'copilot':True}),private_key=private,key_id='fixture')
        async def certificate(challenge,actual):
            assert actual['installationId']==binding['installationId'] and actual['environmentId']==binding['environmentId']
            clock=int(time.time())
            return sign_peer(dict(iss='ati-cloud-platform',aud='ati-agent-session-peer',purpose='agent-session-v2',iat=clock,nbf=clock,exp=clock+120,
                targetInstallationId='remote-backend',targetEnvironmentId='remote-env',targetBindingGeneration='remote-generation',tenantId='tenant',userId='owner',
                agentInstallationId='local-device',agentEnvironmentId='device-env',agentDeviceGeneration='device-generation',challenge=challenge),private_key=private,key_id='fixture')
        async with isolated_database() as db:
            with tempfile.TemporaryDirectory(prefix='ati-wss-',dir='/tmp') as directory:
                root=Path(directory);journal=SessionJournal(root/'protocol.db');native=NativePeer()
                async def start():return native
                runtime=NativeSessionRuntime(journal,root/'workspace',start_client=start);await runtime.start()
                channel=SessionChannel(runtime,certificate,lambda:{'fixture':public})
                notices=[]
                async def notify(identity):notices.append(identity)
                hub=AgentHub(AgentRepository(db.session_factory()),unix_path='',notify=notify);await hub.initialize()
                app=FastAPI()
                from fastapi import WebSocket
                # Keep annotation local import visible to FastAPI's global resolver.
                async def route(peer:WebSocket):
                    await peer.accept();await hub.accept_reverse(peer,binding,grant,'codex')
                app.add_api_websocket_route('/agent/connect',route)
                tls=rsa.generate_private_key(public_exponent=65537,key_size=2048)
                name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'localhost')])
                clock=datetime.now(timezone.utc)
                cert=(x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(tls.public_key()).serial_number(x509.random_serial_number())
                    .not_valid_before(clock-timedelta(minutes=1)).not_valid_after(clock+timedelta(hours=1))
                    .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]),critical=False).sign(tls,hashes.SHA256()))
                cert_path=root/'server.pem';key_path=root/'server-key.pem'
                cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM));key_path.write_bytes(tls.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()));key_path.chmod(0o600)
                trust=ssl.create_default_context(cafile=str(cert_path))
                original_connect=websockets.connect
                def local_tls(url,**kwargs):return original_connect(url,ssl=trust,**kwargs)
                monkeypatch.setattr(websockets,'connect',local_tls)
                server=uvicorn.Server(uvicorn.Config(app,log_config=None,access_log=False,lifespan='off',ssl_certfile=str(cert_path),ssl_keyfile=str(key_path)))
                listener=socket.socket();listener.bind(('127.0.0.1',0));listener.listen(128)
                serving=asyncio.create_task(server.serve(sockets=[listener]));device=None
                async def wait_for(check):
                    async with asyncio.timeout(10):
                        while not await check():await asyncio.sleep(.01)
                async def server_ready():return server.started
                async def connected():return bool(hub.connections.get('local-device') and not hub.connections['local-device'].closed)
                try:
                    await wait_for(server_ready)
                    device=asyncio.create_task(reverse_channel(channel,f'wss://127.0.0.1:{listener.getsockname()[1]}/agent/connect'))
                    await wait_for(connected)
                    assert notices and notices[-1] is None,'Initial transport readiness is pushed without a model event'
                    first=await hub.connection(binding,grant,'codex')
                    assert await hub.connection(binding,grant,'codex','local-device') is first
                    with pytest.raises(AgentError,match='AGENT_SELECTED_DEVICE_OFFLINE'):
                        await hub.connection(binding,grant,'codex','unconnected-device')
                    owner='a'*64;row=await hub.repository.resolve(owner,'copilot-context',first.device,'codex','writer')
                    identity=row['id']
                    def command(method,request,params=None):return dict(sessionId=identity,requestId=request,writerEpoch=1,method=method,params=params or {})
                    created=await first.command(owner,command('session.create','create:'+identity))
                    assert created['result']['nativeSessionId']=='genuine-id-from-synthetic-peer'
                    turn=command('turn.start','native-turn',{'text':'Synthetic remote request'})
                    assert (await first.command(owner,turn))['result']['nativeTurnId']=='genuine-turn-from-synthetic-peer'
                    await native.queue.put(dict(method='item/agentMessage/delta',params={'threadId':created['result']['nativeSessionId'],'delta':'before disconnect'}))
                    async def first_saved():return await hub.repository.cursor(first.device)>=1
                    await wait_for(first_saved);await first.close()
                    before_reconnect=notices.count(None)
                    await native.queue.put(dict(method='item/agentMessage/delta',params={'threadId':created['result']['nativeSessionId'],'delta':'lost tail while offline'}))
                    async def reconnected():return await connected() and hub.connections['local-device'] is not first
                    await wait_for(reconnected)
                    assert notices.count(None)>before_reconnect,'An idle reconnect pushes readiness to restore disabled page controls'
                    second=await hub.connection(binding,grant,'codex')
                    assert second.device==first.device
                    assert (await second.command(owner,command('session.resume','resume')))['result']['nativeSessionId']==created['result']['nativeSessionId']
                    assert (await second.command(owner,turn))['result']['nativeTurnId']=='genuine-turn-from-synthetic-peer'
                    assert sum(method=='turn/start' for method,_ in native.calls)==1
                    async def tail_saved():return len(await hub.repository.events(owner,identity))==2
                    await wait_for(tail_saved)
                    events=await hub.repository.events(owner,identity)
                    assert [row['payload']['params']['delta'] for row in events]==['before disconnect','lost tail while offline']
                    assert first.closed and not native.closed
                finally:
                    if device:device.cancel();await asyncio.gather(device,return_exceptions=True)
                    await hub.close();server.should_exit=True;await asyncio.wait_for(serving,10);listener.close()
                    await runtime.close();await asyncio.gather(*channel.inflight,return_exceptions=True);journal.close()
    asyncio.run(check())
