from contextlib import asynccontextmanager
from types import SimpleNamespace
import json
import sqlite3
import time
from unittest.mock import AsyncMock
import pytest
from fastapi import HTTPException
from src.strategy_spec_service import copilot_plans as api
from src.copilot_service.chat import validate_answer
from tests.test_copilot_trade_plans import grounded


class Repository:
    def __init__(self):
        self.db=sqlite3.connect(':memory:',isolation_level=None,check_same_thread=False);self.db.row_factory=sqlite3.Row
        self.db.executescript('''CREATE TABLE copilot_sessions(id TEXT,owner TEXT);
          CREATE TABLE copilot_turns(id TEXT,session_id TEXT,input_json TEXT,result_json TEXT,feature TEXT,state TEXT);
          CREATE TABLE copilot_context_snapshots(id TEXT,payload_json TEXT);
          CREATE TABLE strategy_deployments(id INTEGER PRIMARY KEY,package_id INTEGER,version_id INTEGER,status TEXT,runtime_override_json TEXT);
          CREATE TABLE strategy_copilot_plan_executions(operation_id TEXT PRIMARY KEY,owner TEXT,turn_id TEXT,plan_id TEXT,request_hash TEXT,request_json TEXT,armed_at REAL,expires_at REAL,deployment_id INTEGER,state TEXT,receipt_json TEXT,created_at REAL,UNIQUE(owner,turn_id,plan_id));''')
        answer,context=grounded();context['contextHash']='a'*64
        result=validate_answer(answer,context);result.update(contextId='1'*32,contextHash=context['contextHash'])
        self.db.execute('INSERT INTO copilot_sessions VALUES (?,?)',('session','owner'))
        self.db.execute('INSERT INTO copilot_turns VALUES (?,?,?,?,?,?)',('1'*32,'session',json.dumps({'text':'Original chart question'}),json.dumps(result),'chat','completed'))
        self.db.execute('INSERT INTO copilot_context_snapshots VALUES (?,?)',('1'*32,json.dumps(context)))
        self.fail_receipt=False

    async def fetch_one(self,sql,args=()):
        row=self.db.execute(sql,args).fetchone();return dict(row) if row else None
    async def execute(self,sql,args=()):
        if sql==api.SCHEMA:return
        if sql.startswith('SELECT GET_LOCK'):return [{'acquired':1}]
        if sql.startswith('SELECT RELEASE_LOCK'):return []
        if self.fail_receipt and "SET state='started'" in sql:
            self.fail_receipt=False;raise RuntimeError('receipt connection lost after native start')
        return self.db.execute(sql,args)
    async def _consume(self,result,*,many):return result
    @asynccontextmanager
    async def session_factory(self):yield self
    async def get_deployment(self,identity):
        return await self.fetch_one('SELECT * FROM strategy_deployments WHERE id=?',(identity,))


@pytest.fixture
def setup(monkeypatch):
    repository=Repository()
    adopter=SimpleNamespace(adopt=AsyncMock(return_value={'packageId':7,'versionId':9}))
    monkeypatch.setattr(api,'NativeCandidateAdopter',lambda service:adopter)
    service=SimpleNamespace(repository=repository)
    async def create(payload):
        repository.db.execute('INSERT INTO strategy_deployments VALUES (1,?,?,?,?)',(payload.package_id,payload.version_id,'draft',json.dumps(payload.runtime_override)))
        return SimpleNamespace(deployment_id=1)
    async def start(identity):repository.db.execute("UPDATE strategy_deployments SET status='running' WHERE id=?",(identity,))
    service.create_deployment=AsyncMock(side_effect=create);service.start_deployment=AsyncMock(side_effect=start)
    payload=api.ExecutePlan(turnId='1'*32,planId='long',quantity=2,targetIndex=0,expiresAt=time.time()+3600)
    return service,adopter,payload,dict(owner='owner',binding={})


@pytest.mark.asyncio
async def test_owned_plan_activation_is_once_and_keeps_exact_context_and_protection(setup):
    service,adopter,payload,identity=setup
    receipt=await api.execute_plan(service,payload,identity,'operator')
    again=await api.execute_plan(service,payload,identity,'operator')
    assert again==receipt
    service.create_deployment.assert_awaited_once();service.start_deployment.assert_awaited_once()
    assert receipt['context']['question']=='Original chart question'
    assert receipt['context']['turnId']=='1'*32
    assert receipt['orderSource']=='copilot'
    assert receipt['stopLossPrice']=='98.25' and receipt['takeProfitPrice']=='104.875'
    created=service.create_deployment.await_args.args[0]
    assert created.runtime_override['_copilotPlan']==receipt['context']
    assert created.runtime_override['quantity']==2
    spec=adopter.adopt.await_args.args[0].normalized_spec
    assert {rule.params.get('reference') for rule in spec.exit_engine_spec.strategy_ee_spec.layers.risk+spec.exit_engine_spec.strategy_ee_spec.layers.profit}=={'copilotStop','copilotTarget'}
    with pytest.raises(HTTPException) as changed:
        await api.execute_plan(service,payload.model_copy(update={'quantity':3}),identity,'operator')
    assert changed.value.detail['code']=='COPILOT_PLAN_ALREADY_ARMED'


@pytest.mark.asyncio
async def test_unknown_receipt_recovers_running_deployment_without_restarting(setup):
    service,_,payload,identity=setup;service.repository.fail_receipt=True
    with pytest.raises(RuntimeError):await api.execute_plan(service,payload,identity,'operator')
    result=await api.execute_plan(service,payload,identity,'operator')
    assert result['deploymentId']==1
    service.create_deployment.assert_awaited_once();service.start_deployment.assert_awaited_once()


@pytest.mark.asyncio
async def test_crash_after_native_creation_recovers_existing_deployment(setup):
    service,_,payload,identity=setup
    original=service.create_deployment.side_effect
    async def lost(payload):await original(payload);raise RuntimeError('unknown create outcome')
    service.create_deployment.side_effect=lost
    with pytest.raises(RuntimeError):await api.execute_plan(service,payload,identity,'operator')
    result=await api.execute_plan(service,payload,identity,'operator')
    assert result['deploymentId']==1
    service.create_deployment.assert_awaited_once();service.start_deployment.assert_awaited_once()


@pytest.mark.asyncio
async def test_owner_expiry_and_stopped_plan_do_not_start_an_order(setup):
    service,_,payload,identity=setup
    with pytest.raises(HTTPException) as foreign:
        await api.execute_plan(service,payload,{**identity,'owner':'foreign'},'operator')
    assert foreign.value.status_code==404
    with pytest.raises(HTTPException) as expired:
        await api.execute_plan(service,payload.model_copy(update={'expires_at':time.time()-1}),identity,'operator')
    assert expired.value.detail['code']=='COPILOT_PLAN_EXPIRED'
    service.create_deployment.assert_not_awaited();service.start_deployment.assert_not_awaited()
    await api.execute_plan(service,payload,identity,'operator')
    service.repository.db.execute("UPDATE strategy_deployments SET status='stopped' WHERE id=1")
    await api.execute_plan(service,payload,identity,'operator')
    service.start_deployment.assert_awaited_once()


def test_plan_api_retains_native_admin_boundary_and_rejects_browser_price_or_connection_overrides(setup):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from ati_shared_sdk.common.http_security import get_current_user
    service,_,payload,_=setup
    app=FastAPI();app.state.strategy_spec_service=service;app.include_router(api.router)
    app.dependency_overrides[get_current_user]=lambda:SimpleNamespace(username='member',roles=())
    client=TestClient(app)
    body=payload.model_dump(by_alias=True)
    assert client.post('/spec/copilot/plans/execute',json=body).status_code==403
    assert client.post('/spec/copilot/plans/execute',json={**body,'broker':'override','stopLossPrice':1}).status_code==422
    service.create_deployment.assert_not_awaited();service.start_deployment.assert_not_awaited()


def test_real_app_service_authentication_and_owned_execution(setup, monkeypatch):
    from fastapi.testclient import TestClient
    from ati_shared_sdk.common.http_security import create_access_token
    from src.strategy_spec_service import application

    service, _, payload, identity = setup
    monkeypatch.setattr(application, '_load_strategy_spec_env', lambda: {'JWT_SECRET': 'fixture-service-key'})
    app = application.create_app()
    app.state.strategy_spec_service = service
    authority = AsyncMock(return_value=identity)
    app.state.copilot_plan_authority = SimpleNamespace(authorize=authority)
    client = TestClient(app)
    path = '/spec/copilot/plans/execute'
    body = payload.model_dump(by_alias=True)

    for token in (None, 'malformed',
                  create_access_token('operator', secret='wrong-key', expire_minutes=1, roles=['admin']),
                  create_access_token('operator', secret='fixture-service-key', expire_minutes=-1, roles=['admin'])):
        headers = {'Authorization': 'Bearer ' + token} if token else {}
        assert client.post(path, json=body, headers=headers).status_code == 401
    authority.assert_not_awaited()
    member = create_access_token('member', secret='fixture-service-key', expire_minutes=1, roles=['user'])
    assert client.post(path, json=body, headers={'Authorization': 'Bearer ' + member}).status_code == 403
    service.create_deployment.assert_not_awaited()
    token = create_access_token('operator', secret='fixture-service-key', expire_minutes=1, roles=['admin'])
    headers = {'Authorization': 'Bearer ' + token}
    assert client.post(path, json={**body, 'broker': 'override'}, headers=headers).status_code == 422
    authority.return_value = {**identity, 'owner': 'different-owner'}
    assert client.post(path, json=body, headers=headers).status_code == 404
    service.create_deployment.assert_not_awaited()
    authority.return_value = identity
    first = client.post(path, json=body, headers=headers)
    assert first.status_code == 200, first.text
    assert first.headers['cache-control'] == 'no-store'
    assert client.post(path, json=body, headers=headers).json() == first.json()
    authority.assert_awaited_with('operator', write=True)
    service.create_deployment.assert_awaited_once()
    service.start_deployment.assert_awaited_once()


@pytest.mark.parametrize('extra', [{'aud': 'trading-browser'}, {'sid': 'browser-session'}, {'token_use': 'access'}, {'iss': 'another-service'}])
def test_real_app_rejects_browser_or_other_audience_credentials(setup, monkeypatch, extra):
    import base64
    import hashlib
    import hmac
    from fastapi.testclient import TestClient
    from src.strategy_spec_service import application

    service, _, payload, _ = setup
    monkeypatch.setattr(application, '_load_strategy_spec_env', lambda: {'JWT_SECRET': 'fixture-service-key'})
    app = application.create_app()
    app.state.strategy_spec_service = service
    app.state.copilot_plan_authority = SimpleNamespace(authorize=AsyncMock())
    encode = lambda value: base64.urlsafe_b64encode(value).rstrip(b'=')
    claims = dict(sub='operator', roles=['admin'], iat=int(time.time()), exp=int(time.time()) + 60, **extra)
    message = encode(b'{"alg":"HS256","typ":"JWT"}') + b'.' + encode(json.dumps(claims).encode())
    token = (message + b'.' + encode(hmac.new(b'fixture-service-key', message, hashlib.sha256).digest())).decode()
    response = TestClient(app).post('/spec/copilot/plans/execute', json=payload.model_dump(by_alias=True), headers={'Authorization': 'Bearer ' + token})
    assert response.status_code == 401
    app.state.copilot_plan_authority.authorize.assert_not_awaited()
    service.create_deployment.assert_not_awaited()
