"""Core transport mirror; authenticated devices cannot select business handlers."""
import asyncio
from contextlib import suppress
import json
import os
import re
import secrets
import time
from uuid import uuid4
from ati_shared_sdk.common.agent_session_grants import verify_peer,AgentPeerError
from .repository import AgentError,canonical,digest

VISIBLE=frozenset({'thread/started','thread/status/changed','thread/tokenUsage/updated','turn/started','turn/completed','turn/plan/updated','error',
    'item/started','item/completed','item/agentMessage/delta','item/commandExecution/outputDelta','item/fileChange/outputDelta',
    'item/mcpToolCall/progress','serverRequest/resolved','item/commandExecution/requestApproval','item/fileChange/requestApproval','item/tool/requestUserInput','ati/requestExpired','ati/taskChanged','mcpServer/elicitation/request','item/tool/requestApproval','task/started','task/progress','task/completed'})


class AgentConnection:
    def __init__(self,repository,receive,send,close,certificate,capabilities,*,notify=None):
        self.repository,self.receive,self.send,self.close_transport=repository,receive,send,close
        self.certificate,self.capabilities=certificate,capabilities
        self.device=digest([certificate['agentInstallationId'],certificate['agentDeviceGeneration'],certificate['targetInstallationId']])
        self.pending={};self.inference_pending={};self.lock=asyncio.Lock();self.closed=False;self.draining=False;self.reader=None;self.notify=notify

    async def start(self):
        await self.write(dict(type='subscribe',after=await self.repository.cursor(self.device)))
        self.reader=asyncio.create_task(self._read())
        return self

    async def write(self,packet):
        if self.closed:raise AgentError('AGENT_OFFLINE',503)
        try:
            async with self.lock,asyncio.timeout(15):await self.send(packet)
        except (OSError,ConnectionError,ValueError,asyncio.TimeoutError):raise AgentError('AGENT_OUTCOME_UNKNOWN',503) from None

    async def command(self,owner,command):
        if len(self.pending)>=64:raise AgentError('AGENT_BACKPRESSURE',429)
        identity=uuid4().hex;future=asyncio.get_running_loop().create_future();self.pending[identity]=future
        try:
            await self.write(dict(type='command',id=identity,owner=owner,command=command))
            async with asyncio.timeout(125):return await future
        except asyncio.TimeoutError:raise AgentError('AGENT_OUTCOME_UNKNOWN',503) from None
        finally:self.pending.pop(identity,None)

    async def inference(self,messages,timeout):
        if self.closed or self.draining:raise AgentError('AGENT_OFFLINE',503)
        if self.capabilities.get('passiveInference') is not True:raise AgentError('LOCAL_AGENT_INFERENCE_UNAVAILABLE',503)
        if len(self.inference_pending)>=8:raise AgentError('LOCAL_AGENT_BUSY',503)
        identity=uuid4().hex;future=asyncio.get_running_loop().create_future();self.inference_pending[identity]=future
        packet=dict(type='inference',id=identity,model=self.capabilities['provider'],messages=messages,timeout=timeout)
        try:
            if len(canonical(packet).encode())>=256000:raise AgentError('LOCAL_AGENT_INPUT_TOO_LARGE',413)
            await self.write(packet)
            async with asyncio.timeout(timeout):return await future
        except asyncio.TimeoutError:raise AgentError('LOCAL_AGENT_TIMEOUT',503) from None
        finally:self.inference_pending.pop(identity,None)

    async def _read(self):
        started=time.monotonic();frames=0;last_type='none'
        try:
            while not self.closed:
                async with asyncio.timeout(35):packet=await self.receive()
                if not isinstance(packet,dict):raise ValueError()
                frames+=1
                # A fixed vocabulary only; a peer must not inject log text.
                last_type=packet.get('type') if packet.get('type') in {'heartbeat','draining','inference.result','receipt','event'} else 'invalid'
                if packet.get('type')=='heartbeat':continue
                if packet.get('type')=='draining':
                    self.draining=True;continue
                if packet.get('type')=='inference.result':
                    result=packet.get('result')
                    if not isinstance(result,dict) or set(result)-{'text','error'} or len(canonical(result).encode())>=480000:raise ValueError()
                    future=self.inference_pending.get(packet.get('id'))
                    if future and not future.done():future.set_result(result)
                    continue
                if packet.get('type')=='receipt':
                    if packet.get('state') not in {'completed','started','rejected','outcome_unknown'} or not isinstance(packet.get('result'),(dict,type(None))):raise ValueError()
                    future=self.pending.get(packet.get('id'))
                    if future and not future.done():future.set_result(dict(state=packet['state'],result=packet['result']))
                    continue
                if (packet.get('type')!='event' or type(packet.get('sequence')) is not int or packet['sequence']<1
                    or not isinstance(packet.get('owner'),str) or not re.fullmatch(r'[0-9a-f]{64}',packet['owner'])
                    or not isinstance(packet.get('sessionId'),str) or not re.fullmatch(r'[0-9a-f]{32}',packet['sessionId'])
                    or not isinstance(packet.get('payload'),dict)):raise ValueError()
                payload=packet['payload'];params=payload.get('params') or {}
                item=params.get('item') if isinstance(params,dict) else None
                if payload.get('method') not in VISIBLE or isinstance(item,dict) and item.get('type') in {'reasoning','reasoningSummary'}:
                    packet=dict(packet,payload={'method':'ati/eventFiltered','params':{}})
                session=await self.repository.record_event(self.device,packet)
                await self.write(dict(type='ack',sequence=packet['sequence']))
                if session and self.notify:await self.notify(session)
        except asyncio.CancelledError:raise
        except Exception as error:
            # Class names and counts diagnose dropped inference without logging
            # native frames, evidence, credentials or exception messages.
            import logging
            log=logging.getLogger(__name__).warning if self.pending or self.inference_pending else logging.getLogger(__name__).info
            log(
                'Agent channel closed exception=%s pending_commands=%s pending_inferences=%s draining=%s age=%.1f frames=%s last_type=%s close_code=%s',
                type(error).__name__, len(self.pending), len(self.inference_pending), self.draining,
                time.monotonic()-started,frames,last_type,
                getattr(error,'code',None) if isinstance(getattr(error,'code',None),int) else None)
        finally:
            self.closed=True
            for future in [*self.pending.values(),*self.inference_pending.values()]:
                if not future.done():future.set_exception(AgentError('AGENT_OUTCOME_UNKNOWN',503))
            with suppress(Exception):await self.close_transport()
            if self.notify:
                with suppress(Exception):await self.notify(None)

    async def close(self):
        self.closed=True
        with suppress(Exception):await self.close_transport()
        if self.reader and self.reader is not asyncio.current_task():
            self.reader.cancel();await asyncio.gather(self.reader,return_exceptions=True)


class AgentHub:
    def __init__(self,repository,*,notify=None,unix_path=None):
        from .passive_http import PassiveHttpInference
        self.passive_http=PassiveHttpInference()
        self.repository,self.notify=repository,notify
        self.credentials=None;self.tasks=[];self.initialized=False;self.closed=False
        self.unix_path=unix_path if unix_path is not None else os.environ.get('ATI_AGENT_SESSION_SOCKET','')
        self.connections={};self.reverse_reservations=set();self.local=None;self.lock=asyncio.Lock()
        self.connection_changed=asyncio.Event()

    async def initialize(self):
        async with self.lock:
            if self.initialized:return
            await self.repository.ensure_schema()
            self.cursor=await self.repository.event_head()
            self.initialized=True
            self.tasks=[asyncio.create_task(self._dispatch()),asyncio.create_task(self._maintain())]

    async def _dispatch(self):
        while not self.closed:
            try:
                rows=await self.repository.notifications(self.cursor)
                for row in rows:
                    if self.notify:await self.notify(row['session_id'])
                    self.cursor=row['event_id']
                if rows:continue
            except Exception:pass
            await asyncio.sleep(.5)

    async def _maintain(self):
        delay=1
        while not self.closed:
            try:
                if self.credentials and self.local and self.local.closed:
                    values=await self.credentials()
                    selected=values[3] if len(values)>3 else None
                    if not self.selection(selected):
                        await self.connection(*values)
                        if self.notify:await self.notify(None)
                        delay=1
            except Exception:delay=min(30,delay*2)
            await asyncio.sleep(delay)

    @staticmethod
    def keys():
        try:
            value=json.loads(os.environ.get('ATI_PRODUCT_GRANT_PUBLIC_KEYS','{}'))
            if not isinstance(value,dict) or not value:raise ValueError()
            return value
        except (ValueError,TypeError):raise AgentError('AGENT_PEER_TRUST_UNCONFIGURED',503) from None

    def proof(self,envelope,binding,challenge):
        try:return verify_peer(envelope,public_keys=self.keys(),binding=binding,challenge=challenge)
        except AgentPeerError as error:raise AgentError(str(error),403) from None

    @staticmethod
    def hello(binding,grant,provider,challenge):
        return dict(type='hello',binding=binding,productGrant=grant,provider=provider,challenge=challenge)

    async def connect_unix(self,binding,grant,provider):
        if not self.unix_path:raise AgentError('AGENT_SESSION_SOCKET_UNCONFIGURED',503)
        reader,writer=await asyncio.open_unix_connection(self.unix_path,limit=2*1024*1024+1)
        async def receive():
            raw=await reader.readline()
            if not raw:raise ConnectionError()
            if len(raw)>2*1024*1024:raise ValueError()
            return json.loads(raw)
        async def send(packet):writer.write(canonical(packet).encode()+b'\n');await writer.drain()
        async def close():writer.close();await writer.wait_closed()
        try:
            challenge=secrets.token_urlsafe(36)
            async with asyncio.timeout(20):
                await send(self.hello(binding,grant,provider,challenge));reply=await receive()
            claims=self.proof(reply.get('certificate'),binding,challenge)
            capabilities=reply.get('capabilities') or {}
            if capabilities.get('protocol')!='ati.agent-session/2' or capabilities.get('provider')!=provider or capabilities.get('online') is not True:raise AgentError('AGENT_SESSION_PROTOCOL_REQUIRED',503)
            return await AgentConnection(self.repository,receive,send,close,claims,capabilities,notify=self.notify).start()
        except BaseException:
            await close();raise

    @staticmethod
    def selection(selected):
        return os.environ.get('ATI_AGENT_SESSION_DEVICE_ID','').strip() if selected is None else selected

    @staticmethod
    def matches(connection,binding,provider):
        claims=connection.certificate
        return (not connection.closed and not connection.draining and claims['exp']>time.time() and connection.capabilities['provider']==provider
            and all(claims[claim]==binding[field] for claim,field in [('targetInstallationId','installationId'),('targetEnvironmentId','environmentId'),('targetBindingGeneration','bindingGeneration'),('tenantId','tenantId'),('userId','userId')]))

    async def connection(self,binding,grant,provider,selected=None):
        selected=self.selection(selected)
        if selected:
            connection=self.connections.get(selected)
            if not connection or connection.closed or connection.draining:raise AgentError('AGENT_SELECTED_DEVICE_OFFLINE',503)
            if not self.matches(connection,binding,provider):raise AgentError('AGENT_SELECTED_DEVICE_BINDING_CHANGED',403)
            return connection
        async with self.lock:
            if self.local and not self.local.closed:
                if self.matches(self.local,binding,provider):return self.local
                await self.local.close()
            try:self.local=await self.connect_unix(binding,grant,provider)
            except AgentError:raise
            except (OSError,ValueError,ConnectionError,asyncio.TimeoutError):raise AgentError('AGENT_SESSION_UNAVAILABLE',503) from None
            return self.local

    async def wait_connection(self,binding,grant,provider,selected=None):
        # Wait for transport reauthentication, without repeating a model call.
        async with asyncio.timeout(20):
            while True:
                self.connection_changed.clear()
                try:return await self.connection(binding,grant,provider,selected)
                except AgentError as error:
                    if error.code!='AGENT_SELECTED_DEVICE_OFFLINE':raise
                await self.connection_changed.wait()

    async def accept_reverse(self,socket,binding,grant,provider):
        challenge=secrets.token_urlsafe(36)
        await socket.send_json(dict(type='challenge',challenge=challenge,target={key:binding[key] for key in ('installationId','environmentId')}))
        async with asyncio.timeout(15):packet=await socket.receive_json()
        if not isinstance(packet,dict) or len(canonical(packet).encode())>16000 or packet.get('type')!='deviceProof' or packet.get('provider')!=provider:raise AgentError('AGENT_PEER_PROOF_REQUIRED',403)
        proof=self.proof(packet.get('certificate'),binding,challenge)
        identity=proof['agentInstallationId']
        if identity in self.reverse_reservations or len(self.connections)>=32:raise AgentError('AGENT_DEVICE_ALREADY_CONNECTING',409)
        self.reverse_reservations.add(identity)
        try:
            previous=self.connections.get(identity)
            if previous and not previous.closed:raise AgentError('AGENT_DEVICE_ALREADY_CONNECTED',409)
            await socket.send_json(self.hello(binding,grant,provider,challenge))
            async with asyncio.timeout(15):reply=await socket.receive_json()
            # A second nonce-bound proof must name the same installation/generation.
            confirmed=self.proof(reply.get('certificate'),binding,challenge)
            fields=('agentInstallationId','agentEnvironmentId','agentDeviceGeneration','targetInstallationId','targetEnvironmentId','targetBindingGeneration','tenantId','userId','challenge')
            if any(confirmed.get(key)!=proof.get(key) for key in fields):raise AgentError('AGENT_PEER_BINDING_CHANGED',403)
            capabilities=reply.get('capabilities') or {}
            if capabilities.get('protocol')!='ati.agent-session/2' or capabilities.get('provider')!=provider or capabilities.get('online') is not True:raise AgentError('AGENT_SESSION_PROTOCOL_REQUIRED',503)
            async def receive():
                packet=await socket.receive_json()
                if len(canonical(packet).encode())>2*1024*1024:raise ValueError()
                return packet
            async def send(packet):
                try:await socket.send_json(packet)
                except Exception:raise ConnectionError() from None
            async def close():
                with suppress(Exception):await socket.close()
            connection=await AgentConnection(self.repository,receive,send,close,confirmed,capabilities,notify=self.notify).start()
            self.connections[identity]=connection
            self.connection_changed.set()
            # An idle reconnect has no native event to wake the page. Publish
            # transport readiness so controls recover after proof renewal.
            try:
                if self.notify:await self.notify(None)
                await connection.reader
            finally:
                if self.connections.get(identity) is connection:self.connections.pop(identity,None)
        finally:self.reverse_reservations.discard(identity)

    async def close(self):
        self.closed=True
        self.passive_http.close()
        for task in self.tasks:task.cancel()
        await asyncio.gather(*self.tasks,return_exceptions=True)
        peers=list(self.connections.values())+([self.local] if self.local else [])
        await asyncio.gather(*(peer.close() for peer in peers),return_exceptions=True)
