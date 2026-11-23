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
    def __init__(self, pending_confirmation=False):
        self.db=sqlite3.connect(':memory:',isolation_level=None,check_same_thread=False);self.db.row_factory=sqlite3.Row
        self.db.executescript('''CREATE TABLE copilot_sessions(id TEXT,owner TEXT);
          CREATE TABLE copilot_turns(id TEXT,session_id TEXT,input_json TEXT,result_json TEXT,feature TEXT,state TEXT);
          CREATE TABLE copilot_context_snapshots(id TEXT,payload_json TEXT);
          CREATE TABLE strategy_deployments(id INTEGER PRIMARY KEY,package_id INTEGER,version_id INTEGER,status TEXT,runtime_override_json TEXT);
          CREATE TABLE strategy_copilot_plan_executions(operation_id TEXT PRIMARY KEY,owner TEXT,turn_id TEXT,plan_id TEXT,request_hash TEXT,request_json TEXT,armed_at REAL,expires_at REAL,deployment_id INTEGER,state TEXT,receipt_json TEXT,created_at REAL,UNIQUE(owner,turn_id,plan_id));''')
        answer,context=grounded();context['contextHash']='a'*64
        if pending_confirmation:
            answer.update(recommendation='HOLD',contingencyPlans=answer.pop('tradePlans'))
        result=validate_answer(answer,context);result.update(contextId='1'*32,contextHash=context['contextHash'])
        self.db.execute('INSERT INTO copilot_sessions VALUES (?,?)',('session','owner'))
        self.db.execute('INSERT INTO copilot_turns VALUES (?,?,?,?,?,?)',('1'*32,'session',json.dumps({'text':'Original chart question'}),json.dumps(result),'chat','completed'))
        self.db.execute('INSERT INTO copilot_context_snapshots VALUES (?,?)',('1'*32,json.dumps(context)))
        self.fail_receipt=False

    async def fetch_one(self,sql,args=()):
        row=self.db.execute(sql,args).fetchone();return dict(row) if row else None
    async def fetch_all(self,sql,args=()):
        self.db.create_function('JSON_UNQUOTE',1,lambda x:x)
        return [dict(row) for row in self.db.execute(sql,args).fetchall()]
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
def setup(monkeypatch, request):
    repository=Repository(pending_confirmation=getattr(request, 'param', False))
    if request.function.__name__ != 'test_real_app_service_authentication_and_owned_execution':
        # Exercise legacy direct internals with a synthetic server-owned
        # immediate plan. The production resolver cannot create one from a bar plan.
        resolve_owned = api.owned_plan

        async def legacy_immediate(*args):
            plan, provenance = await resolve_owned(*args)
            return {**plan, 'trigger': 'immediate'}, provenance

        monkeypatch.setattr(api, 'owned_plan', legacy_immediate)
    adopter=SimpleNamespace(adopt=AsyncMock(return_value={'packageId':7,'versionId':9}))
    monkeypatch.setattr(api,'NativeCandidateAdopter',lambda service:adopter,raising=False)
    service=SimpleNamespace(repository=repository)
    async def create(payload):
        repository.db.execute('INSERT INTO strategy_deployments VALUES (1,?,?,?,?)',(payload.package_id,payload.version_id,'draft',json.dumps(payload.runtime_override)))
        return SimpleNamespace(deployment_id=1)
    async def start(identity):repository.db.execute("UPDATE strategy_deployments SET status='running' WHERE id=?",(identity,))
    service.create_deployment=AsyncMock(side_effect=create);service.start_deployment=AsyncMock(side_effect=start)
    from ati_shared_sdk.common.orders_api import OrderRecordPayload
    retained=[]
    async def submit(intent):
        order=OrderRecordPayload(id=10,adapter_id='fixture',symbol='QQQ',side='BUY',status='Submitted',quantity=2,filled_quantity=0)
        retained.append(order);return SimpleNamespace(order=order)
    service._orders_client=SimpleNamespace(list_orders=AsyncMock(side_effect=lambda _:SimpleNamespace(items=retained)),
        submit_order_intent=AsyncMock(side_effect=submit))
    service._ensure_market_data_client=AsyncMock(return_value=SimpleNamespace(fetch_latest_price=AsyncMock(return_value=SimpleNamespace(price=101))))
    service._resolve_strategy_runtime_contract_identity=AsyncMock(return_value={'local_symbol':'QQQ'})
    service._risk_client=SimpleNamespace(evaluate_order=AsyncMock(return_value=SimpleNamespace(permitted=True)))
    payload=api.ExecutePlan(turnId='1'*32,planId='long',quantity=2,targetIndex=0,expiresAt=time.time()+3600)
    return service,adopter,payload,dict(owner='owner',binding={})


@pytest.mark.asyncio
async def test_owned_plan_activation_is_once_and_keeps_exact_context_and_protection(setup):
    service,adopter,payload,identity=setup
    receipt=await api.execute_plan(service,payload,identity,'operator')
    again=await api.execute_plan(service,payload,identity,'operator')
    assert again==receipt
    service.create_deployment.assert_not_awaited();service.start_deployment.assert_not_awaited();adopter.adopt.assert_not_awaited()
    assert receipt['context']['question']=='Original chart question'
    assert receipt['context']['turnId']=='1'*32
    assert receipt['orderSource']=='copilot'
    assert receipt['stopLossPrice']=='98.25' and receipt['takeProfitPrice']=='104.875'
    assert 'deploymentId' not in receipt
    from src.strategy_spec_service.copilot_order_protection import restore
    spec=restore(receipt['orderProtection'])
    assert {rule.params.get('reference') for rule in spec.exit_engine_spec.strategy_ee_spec.layers.risk+spec.exit_engine_spec.strategy_ee_spec.layers.profit}=={'copilotStop','copilotTarget'}
    with pytest.raises(HTTPException) as changed:
        await api.execute_plan(service,payload.model_copy(update={'quantity':3}),identity,'operator')
    assert changed.value.detail['code']=='COPILOT_PLAN_ALREADY_ARMED'


@pytest.mark.asyncio
async def test_unknown_receipt_recovers_retained_order_without_new_deployment(setup):
    service,_,payload,identity=setup;service.repository.fail_receipt=True
    with pytest.raises(RuntimeError):await api.execute_plan(service,payload,identity,'operator')
    result=await api.execute_plan(service,payload,identity,'operator')
    assert result['order']['id']==10 and 'deploymentId' not in result
    service._orders_client.submit_order_intent.assert_awaited_once()
    service.create_deployment.assert_not_awaited();service.start_deployment.assert_not_awaited()


@pytest.mark.asyncio
async def test_crash_after_native_submission_recovers_existing_order(setup):
    service,_,payload,identity=setup
    original=service._orders_client.submit_order_intent.side_effect
    async def lost(payload):await original(payload);raise RuntimeError('unknown create outcome')
    service._orders_client.submit_order_intent.side_effect=lost
    with pytest.raises(RuntimeError):await api.execute_plan(service,payload,identity,'operator')
    result=await api.execute_plan(service,payload,identity,'operator')
    assert result['order']['id']==10
    service._orders_client.submit_order_intent.assert_awaited_once()
    service.create_deployment.assert_not_awaited();service.start_deployment.assert_not_awaited()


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
    service.start_deployment.assert_not_awaited()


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


@pytest.mark.parametrize('setup', [False, True], indirect=True, ids=['ready', 'pending-confirmation'])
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
    receipt_path = f'/spec/copilot/plans/{payload.turn_id}/{payload.plan_id}'
    assert client.get(receipt_path, headers=headers).json() == {'status': 'not_started'}
    service._orders_client.submit_order_intent.assert_not_awaited()
    first = client.post(path, json=body, headers=headers)
    assert first.status_code == 409, first.text
    assert first.json()['detail']['code'] == 'COPILOT_CONDITIONAL_ARM_REQUIRED'
    assert client.post(path, json=body, headers=headers).json() == first.json()
    authority.assert_awaited_with('operator', write=True)
    assert client.get(receipt_path, headers=headers).json() == {'status': 'not_started'}
    service._orders_client.submit_order_intent.assert_not_awaited()
    service.create_deployment.assert_not_awaited()
    service.start_deployment.assert_not_awaited()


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


@pytest.mark.asyncio
@pytest.mark.parametrize('price,kind', [(99.0,'market'),(100.125,'market'),(101.0,'limit')])
async def test_direct_entry_submits_now_with_native_risk_and_frozen_recovery(setup, price, kind):
    from ati_shared_sdk.common.orders_api import OrderRecordPayload
    service,adopter,payload,identity=setup
    payload=payload.model_copy(update={'execution_mode':'direct'})
    original_get=service.repository.get_deployment
    async def get(identifier):
        row=await original_get(identifier)
        return {**row,'deployment_id':identifier,'package_key':'copilot-fixture','package_name':'Copilot BUY QQQ'}
    service.repository.get_deployment=get
    service.repository.record_event=AsyncMock()
    service._get_version_bundle_or_raise=AsyncMock(return_value=object())
    service._effective_spec_for_deployment=lambda *_:adopter.adopt.await_args.args[0].normalized_spec
    market=SimpleNamespace(fetch_latest_price=AsyncMock(return_value=SimpleNamespace(price=price)))
    service._ensure_market_data_client=AsyncMock(return_value=market)
    service._resolve_strategy_runtime_contract_identity=AsyncMock(return_value={'local_symbol':'QQQ'})
    service._risk_client=SimpleNamespace(evaluate_order=AsyncMock(return_value=SimpleNamespace(permitted=True)))
    order=OrderRecordPayload(id=10,adapter_id='fixture',symbol='QQQ',side='BUY',status='Submitted',quantity=2,filled_quantity=0)
    retained=[]
    async def submit(intent):
        retained.append(order)
        return SimpleNamespace(order=order)
    service._orders_client=SimpleNamespace(list_orders=AsyncMock(side_effect=lambda _:SimpleNamespace(items=retained)),
        submit_order_intent=AsyncMock(side_effect=submit))
    service._publish_runtime_update=AsyncMock()
    service.repository.fail_receipt=True
    with pytest.raises(RuntimeError,match='receipt connection lost'):
        await api.execute_plan(service,payload,identity,'operator')
    # Recover a lost receipt after native dispatch; neither a new quote nor
    # another Risk admission can turn it into a second order.
    receipt=await api.execute_plan(service,payload,identity,'operator')
    assert receipt['status']=='submitted' and receipt['order']['id']==10
    assert receipt['order']['status']=='Submitted' and receipt['order']['filled_quantity']==0
    assert receipt['orderType']==kind
    service._orders_client.submit_order_intent.assert_awaited_once()
    service._risk_client.evaluate_order.assert_awaited_once()
    market.fetch_latest_price.assert_awaited_once()
    intent=service._orders_client.submit_order_intent.await_args.args[0]
    assert intent['orderType']==kind
    assert intent['limitPrice']==(100.125 if kind=='limit' else None)
    assert intent['metadata']['entrySignal']['referenceLevels']=={'copilotStop':98.25,'copilotTarget':104.875}
    risk=service._risk_client.evaluate_order.await_args.args[0]
    assert risk.reference_levels==intent['metadata']['entrySignal']['referenceLevels']
    assert intent['source']=='copilot' and intent['metadata']['copilotContext']['turnId']=='1'*32
    assert 'broker' not in intent and 'account' not in intent
    # There is no background runner or saved strategy for an order plan.
    adopter.adopt.assert_not_awaited();service.create_deployment.assert_not_awaited()
    assert intent['trace']['strategyId']=='copilot'
    assert intent['metadata']['notes'].startswith('copilot | turn=')
    assert risk.deployment_id is None


def canonical_spec(spec):
    return spec.model_dump_json(by_alias=True)


@pytest.mark.asyncio
async def test_direct_risk_refusal_does_not_submit_or_claim_a_fill(setup):
    from src.strategy_spec_service.copilot_direct import submit
    service,_,_,_=setup
    service._orders_client=SimpleNamespace(list_orders=AsyncMock(return_value=SimpleNamespace(items=[])),submit_order_intent=AsyncMock())
    service._risk_client=SimpleNamespace(evaluate_order=AsyncMock(return_value=SimpleNamespace(permitted=False,reason='native risk refused')))
    from src.copilot_service.compiler import compile_workflow
    from src.copilot_service.trade_plans import plan_workflow
    plan=dict(symbol='QQQ',side='buy',timeframe='5m',trigger='close_break',entryPrice='100',stopLossPrice='90',takeProfitPrices=['110'])
    spec=compile_workflow(plan_workflow(plan,identity='fixture',armed_at=time.time(),expires_at=time.time()+3600,target_index=0,direct=True))['normalizedSpec']
    from ati_shared_sdk.common.schemas import StrategySpecDocument
    spec=StrategySpecDocument.model_validate(spec)
    result=await submit(service,dict(intent=dict(intentId='synthetic-direct',symbol='QQQ',side='buy',quantity=1,metadata={'entrySignal':{'entryPrice':100,'referenceLevels':{'copilotStop':90,'copilotTarget':110}}}),
        stopLossPrice='90',riskDistance=10),dict(deployment_id=1,package_key='fixture'),spec)
    assert result=={'status':'Rejected','rejectionReason':'native risk refused'}
    service._orders_client.submit_order_intent.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('side,price,kind', [('sell',99,'limit'),('sell',100,'market'),('sell',101,'market'),('buy',99,'market'),('buy',100,'market'),('buy',101,'limit')])
async def test_direct_routing_is_symmetric_and_uses_exact_planned_limit(setup,side,price,kind):
    from src.strategy_spec_service.copilot_direct import prepare
    from src.copilot_service.compiler import compile_workflow
    from src.copilot_service.trade_plans import plan_workflow
    from ati_shared_sdk.common.schemas import StrategySpecDocument
    service,_,payload,_=setup
    plan=dict(symbol='QQQ',side=side,timeframe='5m',trigger='close_break',entryPrice='100',stopLossPrice='110' if side=='sell' else '90',takeProfitPrices=['90' if side=='sell' else '110'])
    spec=StrategySpecDocument.model_validate(compile_workflow(plan_workflow(plan,identity='fixture',armed_at=time.time(),expires_at=time.time()+3600,target_index=0,direct=True))['normalizedSpec'])
    service._orders_client=object();service._risk_client=object()
    service._ensure_market_data_client=AsyncMock(return_value=SimpleNamespace(fetch_latest_price=AsyncMock(return_value=SimpleNamespace(price=price))))
    service._resolve_strategy_runtime_contract_identity=AsyncMock(return_value={'local_symbol':'QQQ'})
    result=await prepare(service,plan,payload,dict(package_id=7,version_id=9,deployment_id=1,package_key='fixture'),spec,'synthetic-operation',{})
    assert result['orderType']==kind
    assert result['intent']['limitPrice']==(100 if kind=='limit' else None)
    assert result['intent']['side']==side
    assert result['intent']['metadata']['entrySignal']['entryPrice']==(100 if kind=='limit' else price)


@pytest.mark.asyncio
async def test_user_confirmed_prices_and_optional_split_are_saved_without_rewriting_copilot(setup):
    service,adopter,payload,identity=setup
    before=await service.repository.fetch_one('SELECT result_json FROM copilot_turns')
    payload=payload.model_copy(update={'stop_loss_price':97.5,'take_profit_prices':[105,109],'first_take_profit_quantity':1})
    receipt=await api.execute_plan(service,payload,identity,'operator')
    assert receipt['confirmedStopLossPrice']=='97.5'
    assert receipt['confirmedTakeProfitPrices']==['105','109'] and receipt['firstTakeProfitQuantity']==1
    assert receipt['context']['executionOverrides']['source']=='user_confirmed'
    from src.strategy_spec_service.copilot_order_protection import restore
    spec=restore(receipt['orderProtection'])
    rules=spec.exit_engine_spec.strategy_ee_spec.layers.profit
    assert next(rule for rule in rules if rule.params.get('reference')=='copilotPartialTarget').params['closeQuantity']==1
    assert (await service.repository.fetch_one('SELECT result_json FROM copilot_turns'))==before
    assert await api.execute_plan(service,payload,identity,'operator')==receipt
    service.start_deployment.assert_not_awaited()


@pytest.mark.asyncio
async def test_single_target_with_multiple_units_does_not_enable_partial_exit(setup):
    service,adopter,payload,identity=setup
    payload=payload.model_copy(update={'stop_loss_price':97.5,'take_profit_prices':[105]})
    receipt=await api.execute_plan(service,payload,identity,'operator')
    assert receipt['firstTakeProfitQuantity'] is None and receipt['confirmedTakeProfitPrices']==['105']
    from src.strategy_spec_service.copilot_order_protection import restore
    rules=restore(receipt['orderProtection']).exit_engine_spec.strategy_ee_spec.layers.profit
    assert len(rules)==1


@pytest.mark.asyncio
@pytest.mark.parametrize('change',[
 {'stop_loss_price':102}, {'take_profit_prices':[99]},
 {'entry_price':97}, {'entry_price':105},
 {'take_profit_prices':[105,109]}, {'take_profit_prices':[109,105],'first_take_profit_quantity':1},
 {'quantity':1,'take_profit_prices':[105,109],'first_take_profit_quantity':1},
 {'take_profit_prices':[105,109],'first_take_profit_quantity':2},
])
async def test_invalid_user_prices_and_split_do_not_arm_or_submit(setup,change):
    service,_,payload,identity=setup
    with pytest.raises(HTTPException) as failure:
        await api.execute_plan(service,payload.model_copy(update=change),identity,'operator')
    assert failure.value.status_code==422
    service.create_deployment.assert_not_awaited();service.start_deployment.assert_not_awaited()


@pytest.mark.asyncio
async def test_conditional_request_cannot_create_another_background_plan(setup):
    service,_,payload,identity=setup
    with pytest.raises(HTTPException) as blocked:
        await api.execute_plan(service,payload.model_copy(update={'execution_mode':'conditional'}),identity,'operator')
    assert blocked.value.detail['code']=='COPILOT_PLAN_DIRECT_EXECUTION_REQUIRED'
    service.create_deployment.assert_not_awaited()
    service._orders_client.submit_order_intent.assert_not_awaited()


@pytest.mark.asyncio
async def test_expired_unknown_dispatch_can_recover_but_cannot_submit_a_new_order(setup, monkeypatch):
    service,_,payload,identity=setup
    service._orders_client.submit_order_intent.side_effect=RuntimeError('outcome unknown')
    with pytest.raises(RuntimeError,match='outcome unknown'):
        await api.execute_plan(service,payload,identity,'operator')
    monkeypatch.setattr(api.time,'time',lambda:payload.expires_at+1)
    with pytest.raises(HTTPException) as expired:
        await api.execute_plan(service,payload,identity,'operator')
    assert expired.value.detail['code']=='COPILOT_PLAN_EXPIRED'
    service._orders_client.submit_order_intent.assert_awaited_once()
    service._risk_client.evaluate_order.assert_awaited_once()


@pytest.mark.asyncio
async def test_manual_entry_changes_order_routing_without_rewriting_the_plan(setup):
    service, _, payload, identity = setup
    before = await service.repository.fetch_one('SELECT result_json FROM copilot_turns')
    payload = api.ExecutePlan.model_validate({**payload.model_dump(by_alias=True), 'entryPrice': 99})
    receipt = await api.execute_plan(service, payload, identity, 'operator')
    assert receipt['entryPrice'] == 99
    assert receipt['orderType'] == 'limit'
    assert receipt['context']['executionOverrides']['entryPrice'] == '99.0'
    intent = service._orders_client.submit_order_intent.await_args.args[0]
    assert intent['limitPrice'] == 99
    assert await service.repository.fetch_one('SELECT result_json FROM copilot_turns') == before
    assert await api.execute_plan(service, payload, identity, 'operator') == receipt


def test_owned_working_limit_can_be_amended_and_cancelled(setup):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from ati_shared_sdk.common.http_security import get_current_user
    from ati_shared_sdk.common.orders_api import OrderRecordPayload

    service, _, payload, identity = setup
    app = FastAPI()
    app.state.strategy_spec_service = service
    authority = AsyncMock(return_value=identity)
    app.state.copilot_plan_authority = SimpleNamespace(authorize=authority)
    app.include_router(api.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(username='operator', roles=('admin',))
    client = TestClient(app)

    receipt = client.post('/spec/copilot/plans/execute', json=payload.model_dump(by_alias=True)).json()
    assert receipt['orderType'] == 'limit'
    entry = OrderRecordPayload(
        id=10, adapter_id='ibkr_paper', status='Submitted', order_type='LMT', symbol='QQQ',
        quantity=2, filled_quantity=1, limit_price=100.125,
        metrics_owner_id='copilot-plan:'+receipt['operationId'],
    )
    orders = service._orders_client
    orders.get_order = AsyncMock(return_value=entry)
    orders.modify_copilot_entry_limit = AsyncMock(return_value=entry.model_copy(update={'limit_price': 100}))
    orders.cancel_order = AsyncMock(return_value=entry.model_copy(update={'status': 'Cancelled'}))
    path = f'/spec/copilot/plans/{payload.turn_id}/{payload.plan_id}/order'

    authority.return_value = {**identity, 'owner': 'foreign'}
    assert client.patch(path, json={'limitPrice': 100}).status_code == 404
    orders.get_order.assert_not_awaited()
    authority.return_value = identity
    assert client.patch(path, json={'limitPrice': 95}).status_code == 422
    orders.modify_copilot_entry_limit.assert_not_awaited()

    response = client.patch(path, json={'limitPrice': 100})
    assert response.status_code == 200, response.text
    assert response.json()['order']['limit_price'] == 100
    risk_request = service._risk_client.evaluate_order.await_args.args[0]
    assert risk_request.entry_price == 100 and risk_request.quantity == 1
    orders.modify_copilot_entry_limit.assert_awaited_once_with(10, 100)

    response = client.delete(path)
    assert response.status_code == 200 and response.json()['order']['status'] == 'Cancelled'
    orders.cancel_order.assert_awaited_once_with(10)
    orders.get_order.return_value = entry.model_copy(update={'status': 'Filled'})
    assert client.patch(path, json={'limitPrice': 100}).status_code == 409
    assert client.delete(path).status_code == 409
    orders.cancel_order.assert_awaited_once_with(10)
    service._orders_client.submit_order_intent.assert_awaited_once()


@pytest.mark.asyncio
async def test_trailing_protection_freezes_plan_distances_and_reanchors_market_entry_risk(setup):
    service, _, payload, identity = setup
    market = await service._ensure_market_data_client()
    market.fetch_latest_price.return_value = SimpleNamespace(price=99)
    payload = api.ExecutePlan.model_validate({
        **payload.model_dump(by_alias=True), 'entryPrice': 100, 'stopLossPrice': 98,
        'takeProfitPrices': [104, 108], 'firstTakeProfitQuantity': 1, 'eeMode': 'trail_stop',
    })
    receipt = await api.execute_plan(service, payload, identity, 'operator')
    assert receipt['orderType'] == 'market'
    assert receipt['eeMode'] == 'trail_stop'
    assert receipt['trailingPoints'] == {'copilotStop': 2, 'copilotTarget': 8, 'copilotPartialTarget': 4}
    request = service._risk_client.evaluate_order.await_args.args[0]
    assert request.entry_price == 99 and request.stop_price == 97 and request.risk_distance == 2
    assert request.reference_levels == {'copilotStop': 97, 'copilotTarget': 107, 'copilotPartialTarget': 103}
    assert await api.execute_plan(service, payload, identity, 'operator') == receipt
    with pytest.raises(HTTPException) as mismatch:
        await api.execute_plan(service, payload.model_copy(update={'ee_mode': 'fixed'}), identity, 'operator')
    assert mismatch.value.detail['code'] == 'COPILOT_PLAN_ALREADY_ARMED'
