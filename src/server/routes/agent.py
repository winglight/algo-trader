"""Core native Agent UI API. The independent MCP gateway is not routed here."""
import asyncio
from contextlib import suppress
from datetime import datetime,timezone
import os
import json
from typing import Any,Literal
from fastapi import APIRouter,Depends,HTTPException,Request,WebSocket
from fastapi.responses import StreamingResponse,JSONResponse
from pydantic import BaseModel,ConfigDict,Field,field_validator
from ati_shared_sdk.common.http_security import get_current_user
from src.agent_sessions.repository import AgentError,canonical,digest
from src.server.optional_products import require_product
from src.server.license import load_request_license_snapshot
from .ai import service as ai_service

router=APIRouter(tags=['agent-sessions'])


class PassivePeer(BaseModel):
    model_config=ConfigDict(extra='forbid')
    challenge:str=Field(min_length=32,max_length=128)
    certificate:dict


class PassiveResult(BaseModel):
    model_config=ConfigDict(extra='forbid')
    id:str=Field(pattern=r'^[a-f0-9]{32}$')
    result:dict


async def passive_context(request):
    if os.environ.get('ATI_AGENT_REVERSE_ENABLED','false').lower()!='true':
        raise HTTPException(410,detail={'code':'AGENT_SESSION_UNAVAILABLE'})
    runtime=hub(request)
    binding,grant,model,selected=await credentials(request)
    return runtime,binding,model,selected


@router.get('/agent/inference/challenge')
async def passive_challenge(request:Request):
    runtime,binding,_,_=await passive_context(request)
    try:return JSONResponse(runtime.passive_http.challenge(binding),headers={'Cache-Control':'no-store'})
    except AgentError as error:raise HTTPException(error.status,detail={'code':error.code}) from None


@router.post('/agent/inference/session')
async def passive_session(payload:PassivePeer,request:Request):
    runtime,binding,model,selected=await passive_context(request)
    if len(canonical(payload.certificate).encode())>16000:raise HTTPException(413,'Peer proof too large')
    try:
        result=runtime.passive_http.open(payload.challenge,payload.certificate,binding,model,selected,runtime.proof)
        return JSONResponse(result,headers={'Cache-Control':'no-store'})
    except AgentError as error:raise HTTPException(error.status,detail={'code':error.code}) from None


@router.post('/agent/inference/claim')
async def passive_claim(request:Request):
    runtime,binding,model,selected=await passive_context(request)
    try:
        session=runtime.passive_http.authenticate(request.headers.get('authorization'),binding,model,selected)
        packet=await runtime.passive_http.claim(session)
        # Recheck the actual binding after the worker wait, before exposing data.
        _,fresh,active_model,device=await passive_context(request)
        runtime.passive_http.authenticate(request.headers.get('authorization'),fresh,active_model,device)
        return JSONResponse({'request':packet},headers={'Cache-Control':'no-store'})
    except AgentError as error:raise HTTPException(error.status,detail={'code':error.code}) from None


@router.post('/agent/inference/result')
async def passive_result(payload:PassiveResult,request:Request):
    runtime,binding,model,selected=await passive_context(request)
    try:
        session=runtime.passive_http.authenticate(request.headers.get('authorization'),binding,model,selected)
        return JSONResponse(runtime.passive_http.complete(session,payload.id,payload.result),headers={'Cache-Control':'no-store'})
    except AgentError as error:raise HTTPException(error.status,detail={'code':error.code}) from None


def hub(request):
    result=getattr(request.app.state,'agent_session_hub',None)
    if result is None:raise HTTPException(503,detail={'code':'AGENT_STORAGE_UNAVAILABLE'})
    return result


async def credentials(request):
    claims,state=await require_product(request,'copilot',return_state=True)
    provider=await ai_service(request)._store.get()
    if provider.provider_type!='local_agent' or not provider.enabled:
        raise HTTPException(409,detail={'code':'AGENT_REQUIRES_LOCAL_AGENT_PROVIDER'})
    binding={key:claims[key] for key in ('installationId','environmentId','tenantId','userId','leaseId','bindingGeneration')}
    return binding,state['runtime_lease']['product_grant'],provider.model,getattr(provider,'agent_session_device_id',None)


async def owner(request,user):
    state=await load_request_license_snapshot(request)
    lease=state.get('runtime_lease') or {}
    identity=[state.get('install_id'),lease.get('tenant_id'),lease.get('user_id'),user.username]
    if not state.get('environment_id') or not all(isinstance(item,str) and item for item in identity):
        raise HTTPException(403,detail={'code':'PRODUCT_CLOUD_BINDING_REQUIRED'})
    return digest(identity)


def permitted_user(user):
    if 'admin' not in user.roles:raise HTTPException(403,detail={'code':'AGENT_LOCAL_ADMIN_REQUIRED'})


async def ready(request):
    try:
        result=hub(request);await result.initialize()
        return result,await result.connection(*(await credentials(request)))
    except AgentError as error:raise HTTPException(error.status,detail={'code':error.code}) from None


class Resolve(BaseModel):
    model_config=ConfigDict(extra='forbid',populate_by_name=True)
    context_key:str=Field(alias='contextKey',min_length=1,max_length=128)
    writer_id:str=Field(alias='writerId',pattern=r'^[0-9a-f-]{32,40}$')


class Command(BaseModel):
    model_config=ConfigDict(extra='forbid',populate_by_name=True)
    request_id:str=Field(alias='requestId',min_length=1,max_length=128,pattern=r'^[A-Za-z0-9][A-Za-z0-9_.:-]*$')
    writer_id:str=Field(alias='writerId',pattern=r'^[0-9a-f-]{32,40}$')
    writer_epoch:int=Field(alias='writerEpoch',ge=1)
    method:Literal['session.create','session.read','session.resume','turn.start','turn.interrupt','request.reply','writer.takeover','task.list','task.create','task.update','task.cancel']
    params:dict[str,Any]=Field(default_factory=dict)
    @field_validator('params')
    @classmethod
    def bounded(cls,value):
        if len(canonical(value).encode())>100000:raise ValueError('Native command too large')
        return value


def public(session,writer=None):
    return dict(id=session['id'],nativeSessionId=session['native_id'],nativeModel=session.get('native_model'),nativePrepared=bool(session.get('native_prepared')),provider=session['provider'],deviceKey=session['device_key'],writerEpoch=session['writer_epoch'],writerOwned=session['writer_hash']==digest(writer) if writer else False)


@router.get('/agent/capabilities')
async def capabilities(request:Request,user=Depends(get_current_user)):
    permitted_user(user)
    try:
        _,connection=await ready(request)
        return dict(available=True,**connection.capabilities,deviceId=connection.certificate['agentInstallationId'],deviceGeneration=connection.certificate['agentDeviceGeneration'])
    except HTTPException as error:return dict(available=False,reasonCode=error.detail.get('code') if isinstance(error.detail,dict) else 'AGENT_UNAVAILABLE')


@router.get('/agent/devices')
async def devices(request:Request,user=Depends(get_current_user)):
    permitted_user(user)
    try:
        runtime=hub(request);await runtime.initialize()
        binding,_,provider,selected=await credentials(request)
        items=[dict(id=identity,provider=peer.capabilities['provider'],generation=peer.certificate['agentDeviceGeneration'])
            for identity,peer in sorted(runtime.connections.items()) if runtime.matches(peer,binding,provider)]
        return dict(available=True,items=items,effectiveSelection=runtime.selection(selected))
    except HTTPException as error:
        return dict(available=False,items=[],reasonCode=error.detail.get('code') if isinstance(error.detail,dict) else 'AGENT_UNAVAILABLE')


@router.post('/agent/sessions/resolve')
async def resolve(payload:Resolve,request:Request,user=Depends(get_current_user)):
    permitted_user(user)
    identity=await owner(request,user)
    runtime=hub(request);await runtime.initialize()
    existing=await runtime.repository.by_context(identity,payload.context_key)
    if existing:return public(existing,payload.writer_id)
    runtime,connection=await ready(request)
    row=await runtime.repository.resolve(identity,payload.context_key,connection.device,connection.capabilities['provider'],payload.writer_id)
    return public(row,payload.writer_id)


@router.post('/agent/sessions/{identity}/commands')
async def command(identity:str,payload:Command,request:Request,user=Depends(get_current_user)):
    permitted_user(user)
    runtime,connection=await ready(request)
    principal=await owner(request,user)
    try:
        row=await runtime.repository.session(principal,identity)
        if row['device_key']!=connection.device or row['provider']!=connection.capabilities['provider']:raise AgentError('AGENT_NATIVE_DEVICE_CHANGED')
        if payload.method=='session.create' and payload.request_id!='create:'+identity:raise AgentError('AGENT_CREATE_REQUEST_ID_REQUIRED')
        if payload.method=='writer.takeover' and payload.params!={'nextEpoch':payload.writer_epoch+1}:raise AgentError('AGENT_WRITER_FENCED')
        body=dict(sessionId=identity,requestId=payload.request_id,writerEpoch=payload.writer_epoch,method=payload.method,params=payload.params)
        previous=await runtime.repository.reserve(principal,identity,payload.writer_id,payload.request_id,body)
        if previous:return dict(previous,session=public(await runtime.repository.session(principal,identity),payload.writer_id))
        try:receipt=await connection.command(principal,body)
        except AgentError:
            await runtime.repository.receipt(principal,identity,payload.request_id,body,dict(state='outcome_unknown',result={'code':'AGENT_OUTCOME_UNKNOWN'}),payload.writer_id)
            raise
        await runtime.repository.receipt(principal,identity,payload.request_id,body,receipt,payload.writer_id)
        return dict(receipt,session=public(await runtime.repository.session(principal,identity),payload.writer_id))
    except AgentError as error:raise HTTPException(error.status,detail={'code':error.code}) from None


@router.get('/agent/sessions/{identity}/events')
async def events(identity:str,request:Request,user=Depends(get_current_user)):
    permitted_user(user)
    principal=await owner(request,user);runtime=hub(request);await runtime.initialize()
    try:await runtime.repository.session(principal,identity)
    except AgentError as error:raise HTTPException(error.status,detail={'code':error.code}) from None
    try:
        cursor=int(request.headers.get('last-event-id',request.query_params.get('after','0')))
        if cursor<0:raise ValueError()
    except ValueError:raise HTTPException(400,detail={'code':'AGENT_CURSOR_INVALID'}) from None
    notifications=getattr(request.app.state,'websocket_hub',None)
    if notifications is None:raise HTTPException(503,detail={'code':'AGENT_PUSH_UNAVAILABLE'})
    async def stream():
        nonlocal cursor
        queue=asyncio.Queue(maxsize=1)
        def changed(topic,payload):
            if topic=='license.snapshot' or topic=='agent.session.changed' and (not payload.get('sessionId') or payload['sessionId']==identity):
                if queue.empty():queue.put_nowait(True)
        notifications.add_broadcast_listener(changed)
        try:
            queue.put_nowait(True)
            while True:
                remaining=(user.expires_at-datetime.now(timezone.utc)).total_seconds()
                if remaining<=0:return
                try:
                    async with asyncio.timeout(min(15,remaining)):await queue.get()
                except asyncio.TimeoutError:
                    yield ': keepalive\n\n';continue
                fresh=Request({**request.scope,'state':{}})
                if await owner(fresh,user)!=principal:return
                while True:
                    rows=await runtime.repository.events(principal,identity,cursor)
                    for row in rows:
                        cursor=row['sequence']
                        yield 'id: '+str(cursor)+'\nevent: agent\ndata: '+canonical(row)+'\n\n'
                    if len(rows)<100:break
                yield 'event: transport\ndata: {"type":"agent.transport.changed"}\n\n'
        finally:notifications.remove_broadcast_listener(changed)
    return StreamingResponse(stream(),media_type='text/event-stream',headers={'Cache-Control':'no-store','X-Accel-Buffering':'no'})


@router.get('/agent/sessions/{identity}/history')
async def history(identity:str,request:Request,before:int|None=None,user=Depends(get_current_user)):
    permitted_user(user)
    runtime=hub(request);await runtime.initialize()
    try:return await runtime.repository.history(await owner(request,user),identity,before)
    except AgentError as error:raise HTTPException(error.status,detail={'code':error.code}) from None


@router.websocket('/agent/connect')
async def connect(socket:WebSocket):
    if os.environ.get('ATI_AGENT_REVERSE_ENABLED','false').lower()!='true':
        await socket.close(code=1008);return
    # No user token or Cloud device credential is accepted here. Before sending
    # product data the remote device must prove this backend's fresh nonce.
    try:
        runtime=hub(socket);await runtime.initialize()
        binding,grant,provider,_=await credentials(socket)
        await socket.accept()
        await runtime.accept_reverse(socket,binding,grant,provider)
    except Exception:
        with suppress(Exception):await socket.close(code=1008)
