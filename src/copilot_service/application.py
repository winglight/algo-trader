"""Optional Copilot HTTP service; browser traffic enters through backend."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime,timezone
from decimal import Decimal
import json
import hashlib
from time import perf_counter
from typing import Any,Literal
from fastapi import FastAPI,Depends,Request,Query,Response
from fastapi.responses import JSONResponse,StreamingResponse
from pydantic import BaseModel,ConfigDict,Field,field_validator
from ati_shared_sdk.common.http_security import AuthenticatedUser,get_current_user,verify_token,parse_authorization_header,InvalidTokenError
from ati_shared_sdk.common.workflow_timeframes import require_fixed_bar_timeframe_seconds
from .repository import CopilotError
from .generation import canonical
from .lab_prompt import parse_lab_prompt
from ati_shared_sdk.common.copilot_assessments import AssessmentError


class NativeAssessmentReference(BaseModel):
    model_config=ConfigDict(extra='forbid',populate_by_name=True)
    event_id:str=Field(alias='eventId',pattern=r'^[0-9a-f]{64}$')
    subject_version:str=Field(alias='subjectVersion',pattern=r'^[0-9a-f]{64}$')


class NativeAssessmentRequest(NativeAssessmentReference):
    policy_revision:int=Field(alias='policyRevision',ge=0)


class ScopeRequest(BaseModel):
    model_config=ConfigDict(extra='forbid')
    scope: dict[str,Any]

    @field_validator('scope')
    @classmethod
    def scope_limit(cls,value):
        if not value or len(canonical(value).encode())>8000:
            raise ValueError('A bounded business scope is required')
        return value


class AnalysisContext(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    instrument: str=Field(min_length=1,max_length=64)
    timeframe: str=Field(min_length=1,max_length=16)

    @field_validator('instrument')
    @classmethod
    def normalize_instrument(cls,value):
        if not value.isprintable():
            raise ValueError('Invalid instrument')
        return value.upper()

    @field_validator('timeframe')
    @classmethod
    def fixed_timeframe(cls,value):
        require_fixed_bar_timeframe_seconds(value)
        return value


class TurnRequest(BaseModel):
    model_config=ConfigDict(extra='forbid',populate_by_name=True)
    request_id: str=Field(alias='requestId',min_length=1,max_length=128)
    text: str=Field(min_length=1,max_length=20000)
    feature: Literal['chat','strategy.generate','plan.prepare']='chat'
    constraints: dict[str,Any]=Field(default_factory=dict)
    analysis_context: AnalysisContext | None=Field(default=None,alias='analysisContext')

    @field_validator('constraints')
    @classmethod
    def constraints_limit(cls,value):
        if len(canonical(value).encode())>16000:
            raise ValueError('Context is too large')
        return value

    @field_validator('text')
    @classmethod
    def text_required(cls,value):
        if not value.strip():
            raise ValueError('Text is required')
        return value


class RecommendationSettingsWrite(BaseModel):
    model_config = ConfigDict(extra='forbid')
    minimum_reward_risk: Decimal = Field(alias='minimumRewardRisk', gt=0, max_digits=6, decimal_places=2)
    expected_revision: int = Field(alias='expectedRevision', strict=True, ge=0, le=2**53-2)


class AdoptVersion(BaseModel):
    model_config=ConfigDict(extra='forbid',populate_by_name=True)
    request_id:str=Field(alias='requestId',min_length=1,max_length=128)
    version:int=Field(ge=1)
    version_hash:str=Field(alias='versionHash',pattern=r'^[0-9a-f]{64}$')


class EditCandidate(BaseModel):
    model_config=ConfigDict(extra='forbid',populate_by_name=True)
    request_id:str=Field(alias='requestId',min_length=1,max_length=128)
    expected_version:int=Field(alias='expectedVersion',ge=1)
    workflow:dict[str,Any]

    @field_validator('workflow')
    @classmethod
    def bounded(cls,value):
        if len(canonical(value).encode())>256000:
            raise ValueError('Candidate is too large')
        return value


def create_app(service,*,jwt_secret,start_callbacks=(),close_callbacks=()):
    @asynccontextmanager
    async def lifespan(app):
        try:
            for start in start_callbacks:
                await start()
            await service.start()
            yield
        finally:
            await service.close()
            for close in close_callbacks:
                await close()

    app=FastAPI(title='ATI Trading System Copilot',lifespan=lifespan)
    app.state.auth_optional=False
    app.state.copilot=service

    @app.exception_handler(CopilotError)
    async def domain_error(request,error):
        return JSONResponse({'detail':{'code':error.code}},status_code=error.status,headers={'Cache-Control':'no-store'})

    @app.exception_handler(AssessmentError)
    async def assessment_error(request,error):
        return JSONResponse({'detail':{'code':error.code}},status_code=409,headers={'Cache-Control':'no-store'})

    def native_assessment_role(request):
        from ati_shared_sdk.common.options.errors import OptionDomainError
        instance=getattr(service,'assessments',None)
        if instance is None:raise CopilotError('COPILOT_ASSESSMENT_UNAVAILABLE',503)
        try:return instance,instance.auth.authenticate(request.headers.get('authorization'),allowed=frozenset({'orders','risk'}))
        except OptionDomainError as error:raise CopilotError(error.code,error.status) from None

    @app.post('/internal/copilot/assessments')
    async def native_assessment(payload:NativeAssessmentRequest,request:Request):
        instance,role=native_assessment_role(request)
        return await instance.evaluate(role,payload.event_id,payload.subject_version,payload.policy_revision)

    @app.post('/internal/copilot/assessments/{identity}/validate')
    async def validate_native_assessment(identity:str,payload:NativeAssessmentReference,request:Request):
        instance,role=native_assessment_role(request)
        return dict(valid=await instance.validate(role,identity,payload.event_id,payload.subject_version),executionAuthority=False)

    @app.middleware('http')
    async def authenticate(request,call_next):
        token=parse_authorization_header(request.headers.get('authorization'))
        if token:
            try:
                claims=verify_token(token,jwt_secret)
                request.state.user=AuthenticatedUser(username=str(claims['sub']),roles=tuple(claims.get('roles',[])),
                    issued_at=datetime.fromtimestamp(claims['iat'],timezone.utc),expires_at=datetime.fromtimestamp(claims['exp'],timezone.utc))
            except (InvalidTokenError,KeyError,ValueError,TypeError):
                request.state.auth_error='Invalid local user credential'
        response=await call_next(request)
        response.headers['Cache-Control']='no-store'
        return response

    @app.get('/health')
    async def health():
        return JSONResponse({'ok':service.healthy},status_code=200 if service.healthy else 503)

    @app.get('/copilot/capabilities')
    async def capabilities(scope:str|None=None,user=Depends(get_current_user)):
        try:
            parsed=json.loads(scope) if scope else {}
            if not isinstance(parsed,dict) or len(canonical(parsed).encode())>8000:raise ValueError()
        except ValueError:raise CopilotError('COPILOT_SCOPE_INVALID',400) from None
        identity=await service.authority.authorize(user.username,products=products(parsed))
        agent=await service.agent.capabilities(user.username,user.roles) if service.agent is not None and identity['authorized'] else dict(available=False,reasonCode='AGENT_SESSION_PROTOCOL_REQUIRED')
        active=agent.get('available') is True
        return dict(authorized=identity['authorized'],reasonCode=identity['reasonCode'],
                    modes=['inference','agent'] if active else ['inference'],agentMode=active,agentUnavailableReason=None if active else agent.get('reasonCode'),agentCapabilities=agent,
                    features=[dict(id='chat',title='问答',requires=['copilot']),dict(id='strategy.generate',title='生成策略候选',requires=['copilot'])]+([dict(id='strategy.adopt',title='采用候选',requires=['copilot'])] if service.native is not None else []))

    def products(scope):
        return ('copilot','options') if str(scope.get('domain','')).startswith('options.') else ('copilot',)

    from .prompt_research import install
    install(app, service)

    @app.get('/copilot/recommendation-settings')
    async def recommendation_settings(user=Depends(get_current_user)):
        identity = await service.authority.authorize(user.username)
        return await service.repository.recommendation_settings(identity['owner'])

    @app.post('/copilot/recommendation-settings')
    async def save_recommendation_settings(payload: RecommendationSettingsWrite, user=Depends(get_current_user)):
        identity = await service.authority.authorize(user.username, write=True)
        return await service.repository.save_recommendation_settings(
            identity['owner'], payload.minimum_reward_risk, payload.expected_revision)

    @app.get('/copilot/sessions')
    async def recent_sessions(response:Response,limit:int=Query(20,ge=1,le=50),has_activity:bool=False,user=Depends(get_current_user)):
        started=perf_counter()
        owner=await service.authority.authorize(user.username)
        authorized=perf_counter()
        items=await service.repository.recent_sessions(owner['owner'],limit,has_activity=has_activity)
        queried=perf_counter()
        response.headers['Server-Timing']=f'copilot_auth;dur={(authorized-started)*1000:.2f}, copilot_query;dur={(queried-authorized)*1000:.2f}'
        return dict(items=items)

    @app.post('/copilot/sessions/resolve')
    async def resolve(payload:ScopeRequest,user=Depends(get_current_user)):
        if 'automationTask' in payload.scope:
            raise CopilotError('COPILOT_NOT_FOUND',404)
        identity=await service.authority.authorize(user.username,products=products(payload.scope))
        if not identity['authorized']:
            key=hashlib.sha256(canonical(payload.scope).encode()).hexdigest()
            prior=await service.repository.fetch_one('SELECT id,scope_json,event_seq,active_turn FROM copilot_sessions WHERE owner=? AND scope_key=?',(identity['owner'],key))
            if prior is None:
                raise CopilotError(identity['reasonCode'],403)
            return dict(id=prior['id'],scope=json.loads(prior['scope_json']),cursor=prior['event_seq'],
                        activeTurn=prior['active_turn'],authorized=False,canAdopt=False)
        resolved=await service.repository.resolve(identity['owner'],payload.scope)
        return dict(resolved,authorized=True,canAdopt=service.native is not None)

    @app.post('/copilot/trading-prompt/validate')
    async def validate_trading_prompt(payload:dict,user=Depends(get_current_user)):
        await service.authority.authorize(user.username,write=True)
        text=payload.get('text')
        try:
            validated=parse_lab_prompt(text) if isinstance(text,str) and len(text)<=20000 else None
        except ValueError as error:
            raise CopilotError(str(error),422) from None
        if not validated:raise CopilotError('INVALID_TRADING_PROMPT',422)
        return validated

    @app.get('/copilot/sessions/{identity}/messages')
    async def messages(identity:str,before:str|None=None,limit:int=Query(30,ge=1,le=100),user=Depends(get_current_user)):
        owner=await service.authority.authorize(user.username)
        rows=await service.repository.history(owner['owner'],identity,before,limit)
        return dict(items=rows,nextCursor=rows[-1]['id'] if len(rows)==limit else None)

    @app.post('/copilot/sessions/{identity}/turns',status_code=202)
    async def send(identity:str,payload:TurnRequest,user=Depends(get_current_user)):
        owner=await service.authority.authorize(user.username,write=True)
        parent=await service.repository.session(owner['owner'],identity)
        scope=json.loads(parent['scope_json'])
        if 'automationTask' in scope:
            raise CopilotError('COPILOT_NOT_FOUND',404)
        required=products(scope)
        owner=await service.authority.authorize(user.username,write=True,products=required)
        body=payload.model_dump(exclude={'request_id'},exclude_none=True)
        try:
            lab=parse_lab_prompt(payload.text)
        except ValueError as error:
            raise CopilotError(str(error),422) from None
        if lab:
            if payload.feature!='chat':
                raise CopilotError('UNSUPPORTED_TRADING_TASK',422)
            body['_lab_chart']=True
            body['analysis_context']=lab['context']
            body['constraints']={'contextReferences':{'domain':'chart',**lab['context']}}
            lab_request='请仅给出方向信号、等待条件和缺失数据。' if lab['task']=='signal' else '请分析并给出条件交易计划，证据不足时明确等待。'
            body['text']=('ATI_LAB_SIGNAL ' if lab['task']=='signal' else '')+lab_request+canonical(lab['strategy'])
        body.update(_products=required,_principal=user.username,_principalRoles=list(user.roles),_authorizationRevision=owner['revision'],_productBinding=owner['binding'])
        result=await service.repository.begin(owner['owner'],identity,payload.request_id,body)
        service.wake.set()
        return result

    @app.post('/copilot/turns/{identity}/interrupt')
    async def interrupt(identity:str,user=Depends(get_current_user)):
        owner=await service.authority.authorize(user.username)
        return await service.repository.interrupt(owner['owner'],identity)

    @app.get('/copilot/contexts/{identity}')
    async def read_context(identity:str,user=Depends(get_current_user)):
        owner=await service.authority.authorize(user.username)
        return await service.repository.context(owner['owner'],identity)

    @app.get('/copilot/artifacts/{identity}')
    async def artifact(identity:str,version:int|None=Query(None,ge=1),user=Depends(get_current_user)):
        owner=await service.authority.authorize(user.username)
        return await service.repository.artifact(owner['owner'],identity,version)

    @app.post('/copilot/artifacts/{identity}/versions')
    async def edit_candidate(identity:str,payload:EditCandidate,user=Depends(get_current_user)):
        owner=await service.authority.authorize(user.username,write=True)
        original=await service.repository.artifact(owner['owner'],identity,payload.expected_version)
        parent=await service.repository.session(owner['owner'],original['sessionId'])
        await service.authority.authorize(user.username,write=True,products=products(json.loads(parent['scope_json'])))
        from .versions import edited_candidate
        result=edited_candidate(original,payload.workflow,payload.expected_version)
        return await service.repository.save_version(owner['owner'],identity,payload.request_id,payload.expected_version,payload.workflow,result)

    @app.post('/copilot/artifacts/{identity}/adopt',status_code=202)
    async def adopt_candidate(identity:str,payload:AdoptVersion,user=Depends(get_current_user)):
        if service.native is None:
            raise CopilotError('COPILOT_NATIVE_SPEC_UNAVAILABLE',503)
        owner=await service.authority.authorize(user.username,write=True)
        candidate=await service.repository.artifact(owner['owner'],identity,payload.version)
        parent=await service.repository.session(owner['owner'],candidate['sessionId'])
        required=products(json.loads(parent['scope_json']))
        owner=await service.authority.authorize(user.username,write=True,products=required)
        if candidate['versionHash']!=payload.version_hash:
            raise CopilotError('COPILOT_VERSION_CONFLICT')
        if candidate['state']!='valid_candidate' or not candidate.get('adoptionEligible'):
            raise CopilotError('COPILOT_CANDIDATE_NOT_ADOPTABLE',422)
        from .compiler import compile_workflow
        current=compile_workflow(candidate['workflow'])
        if not current['adoptionEligible'] or canonical(current['normalizedSpec'])!=canonical(candidate.get('normalizedSpec')):
            raise CopilotError('COPILOT_CANDIDATE_REVALIDATION_REQUIRED')
        # Native identity is stable across explicit recovery attempts. New
        # browser request IDs never create another native package/version.
        native=dict(requestId='adopt:'+identity+':'+str(payload.version),candidateId=identity,version=payload.version,
                    versionHash=payload.version_hash,normalizedSpec=candidate['normalizedSpec'])
        body=dict(feature='strategy.adopt',text=candidate['workflow']['name'],constraints=dict(artifactId=identity,version=payload.version),
            _adoption=native,_principal=user.username,_principalRoles=list(user.roles),_products=required,
            _authorizationRevision=owner['revision'],_productBinding=owner['binding'])
        result=await service.repository.begin(owner['owner'],candidate['sessionId'],payload.request_id,body)
        service.wake.set()
        return result

    @app.get('/copilot/sessions/{identity}/events')
    async def events(identity:str,request:Request,cursor:int=Query(0,ge=0),user=Depends(get_current_user)):
        owner=await service.authority.authorize(user.username)
        parent=await service.repository.session(owner['owner'],identity)
        raw=request.headers.get('Last-Event-ID')
        if raw is not None:
            if not raw.isdecimal() or len(raw)>20:
                raise CopilotError('COPILOT_CURSOR_INVALID',400)
            cursor=int(raw)
        if cursor>parent['event_seq']:
            raise CopilotError('COPILOT_CURSOR_INVALID',409)
        async def stream():
            after=cursor
            # Subscribe before the initial durable read to avoid a lost event.
            async with service.listen(identity) as queue:
                yield ': connected\n\n'
                while True:
                    current=await service.authority.authorize(user.username)
                    if user.is_expired or current['owner']!=owner['owner']:
                        return
                    rows=await service.repository.events(owner['owner'],identity,after)
                    for row in rows:
                        after=row['sequence']
                        yield f'id: {after}\nevent: copilot\ndata: {canonical(row)}\n\n'
                    if len(rows)==200:
                        continue
                    while True:
                        remaining=(user.expires_at-datetime.now(timezone.utc)).total_seconds()
                        if remaining<=0:
                            return
                        try:
                            await asyncio.wait_for(queue.get(),min(15,remaining))
                            break
                        except asyncio.TimeoutError:
                            current=await service.authority.authorize(user.username)
                            if user.is_expired or current['owner']!=owner['owner']:
                                return
                            yield ': keepalive\n\n'
        return StreamingResponse(stream(),media_type='text/event-stream',headers={'X-Accel-Buffering':'no','Cache-Control':'no-store'})
    return app
