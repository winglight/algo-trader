"""Actual shared MariaDB/HTTP assessments with declared native fixture events.

No production database, broker connection or financial order is used. Set
ATI_COPILOT_REAL_CODEX_IMAGE to exercise the native Codex adapter as well.
"""
import asyncio
from copy import deepcopy
from datetime import datetime,timezone
import json
import os
from pathlib import Path
from types import SimpleNamespace as N
import pytest
import httpx
from ati_shared_sdk.common.copilot_assessments import AssessmentRepository,AssessmentPolicy,AssessmentError,NativeAssessmentGate,canonical
from ati_shared_sdk.common.orders import OrderSide,OrderStatus
from src.ai_provider.provider import LocalLlmProviderStore,LocalLlmProviderWrite
from src.copilot_service.assessments import AssessmentService
from src.copilot_service.assessment_evidence import AssessmentEvidence
from src.copilot_service.application import create_app
from src.orders.copilot_assessment import post_event
from src.orders.models import OrderRecord
from src.risk_service.option_copilot import assess as option_assess
from tests.mariadb_fixture import isolated_database

async def real_codex(prompt):
    auth=Path(os.environ.get('CODEX_HOME',str(Path.home()/'.codex')))/'auth.json'
    assert auth.is_file(),'Existing native Codex login required'
    code="""import os,sys
from pathlib import Path
sys.path.insert(0,'/opt/ati')
from agent_container import import_auth
Path(os.environ['CODEX_HOME']).mkdir(parents=True,exist_ok=True)
import_auth()
Path(os.environ['CODEX_HOME'],'config.toml').write_text('model = "gpt-6.1-sol"\\nmodel_reasoning_effort = "low"\\n')
for directory in (Path(os.environ['CODEX_HOME']),Path(os.environ['HOME'])):
 directory.mkdir(parents=True,exist_ok=True)
 for path in [directory,*directory.rglob('*')]:os.chown(path,10001,10001)
os.setgid(10001);os.setuid(10001)
from worker_orchestrator.codex_agent_adapter import main
main()
"""
    process=await asyncio.create_subprocess_exec('docker','run','--rm','-i','--entrypoint','python',
        '-e','ATI_AGENT_PROVIDER=codex','-e','CODEX_HOME=/tmp/codex','-e','HOME=/tmp/native-home',
        '--mount','type=bind,source='+str(auth)+',target=/run/ati-native-auth,readonly',
        os.environ['ATI_COPILOT_REAL_CODEX_IMAGE'],'-c',code,stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
    stdout,stderr=await process.communicate(canonical(dict(prompt=prompt,variables={})).encode())
    assert process.returncode==0,'Native Codex adapter failed (credentials are never included in this error)'
    value=json.loads(stdout);return value['json_payload'] or json.loads(value['text'])

@pytest.mark.integration
def test_order_intent_submission_fill_and_options_assessments_share_native_records(caplog):
 async def check():
  async with isolated_database() as db:
   repo=AssessmentRepository(db.session_factory())
   await repo.execute('CREATE TABLE config(config_key VARCHAR(255) PRIMARY KEY,config_value LONGTEXT,description TEXT)')
   await repo.ensure_schema()
   store=LocalLlmProviderStore(db.session_factory(),encryption_secret='declared-isolated-fixture')
   await store.save(LocalLlmProviderWrite(providerType='local_agent',baseUrl='local-agent://installed',model='codex',expectedRevision=0))
   policy=await repo.save_policy(AssessmentPolicy(mode='REQUIRED',timeoutSeconds=45,ttlSeconds=120),0)
   binding={name:'fixture-'+name for name in ('installationId','environmentId','tenantId','userId','leaseId','bindingGeneration')}
   calls=[]
   class Authority:
    async def authorize(self,username,*,write=False,products=()):
     assert username in {'system:orders','system:risk'} and write
     assert products in {('copilot',),('copilot','options')}
     return dict(owner='a'*64,binding=deepcopy(binding))
   class AI:
    async def complete_with_receipt(self,**kwargs):
     packet=json.loads(kwargs['prompt']);calls.append(packet)
     if os.environ.get('ATI_COPILOT_REAL_CODEX_IMAGE'):output=await real_codex(kwargs['prompt'])
     else:output=dict(result='PASS',reasonCodes=['DECLARED_FIXTURE_REVIEW'],answer='Declared native fixture reviewed.',evidenceRefs=[part['id'] for part in packet['evidence']['parts']],facts=[],missingInputs=[],executionAuthority=False)
     return dict(output=output,providerVersion=await repo.provider_version(),providerRevision=1)
   def native(request):
    now=datetime.now(timezone.utc).isoformat()
    if request.url.path=='/market/price/latest':return httpx.Response(200,json=dict(price=100,timestamp=now))
    if request.url.path=='/account/summary':return httpx.Response(200,json=dict(account='fixture-only',updated_at=now,fields={},metrics=dict(available_funds=100000)))
    if request.url.path=='/account/positions':return httpx.Response(200,json=dict(account='fixture-only',updated_at=now,positions=[],count=0))
    if request.url.path=='/risk/rules':return httpx.Response(200,json=dict(items=[]))
    raise AssertionError('Unreviewed source read')
   async def url():return 'http://native'
   service=AssessmentService(repo,AI(),Authority(),AssessmentEvidence(url,'fixture-secret',transport=httpx.MockTransport(native)),tokens=json.dumps({'orders':'o'*32,'risk':'r'*32}))
   app=create_app(N(assessments=service),jwt_secret='fixture-secret')
   async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://copilot') as client:
    def gate(role):
     async def evaluate(subject,policy):
      response=await client.post('/internal/copilot/assessments',headers={'Authorization':'Bearer '+('o' if role=='orders' else 'r')*32},json=dict(eventId=subject['event_id'],subjectVersion=subject['subject_version'],policyRevision=policy.revision));assert response.status_code==200,response.text
     async def validate(receipt):return await service.validate(role,receipt['id'],receipt['event_id'],receipt['subject_version'])
     async def owner():return deepcopy(binding)
     return NativeAssessmentGate(repo,role,evaluate,validate,binding_reader=owner)
    orders=gate('orders');risk=gate('risk')
    intent=dict(instrument='QQQ',orderId=101,orderReference='fixture-intent',order=dict(side='BUY',quantity=1))
    try:
     receipt=await orders.admit('STOCK','fixture-intent',intent)
     assert receipt['result']=='PASS'
    except AssessmentError as error:
     assert os.environ.get('ATI_COPILOT_REAL_CODEX_IMAGE') and error.code in {'COPILOT_ASSESSMENT_REVIEW','COPILOT_ASSESSMENT_BLOCK','COPILOT_ASSESSMENT_UNKNOWN'}
    assert (await repo.order_results(101,'fixture-intent'))[0]['mode']=='REQUIRED'
    await repo.save_policy(AssessmentPolicy(mode='ADVISORY',timeoutSeconds=45,ttlSeconds=120),policy.revision)
    record=OrderRecord(id=102,command_id='fixture-post',symbol='QQQ',sec_type='STK',side=OrderSide.BUY,quantity=1,status=OrderStatus.SUBMITTED)
    await post_event(orders,record,'SUBMITTED');await asyncio.gather(*orders.tasks)
    record.status=OrderStatus.FILLED;record.filled_quantity=1;record.avg_fill_price=100
    await post_event(orders,record,'FILL',event_time=datetime.now(timezone.utc).isoformat(),fill_delta=1);await asyncio.gather(*orders.tasks)
    results=await repo.order_results(102,'fixture-post')
    assert len(results)==2 and all(item['result']['result'] in ({'PASS','REVIEW','BLOCK','UNKNOWN'} if os.environ.get('ATI_COPILOT_REAL_CODEX_IMAGE') else {'PASS'}) and item['mode']=='ADVISORY' for item in results)
    stamp=datetime.now(timezone.utc).isoformat()
    dump=lambda data:N(model_dump=lambda **kwargs:data)
    account=N(observation=N(as_of=stamp,model_dump=lambda **kwargs:dict(as_of=stamp)),ownership=N(checkpoint=1,as_of=stamp,complete=True),capabilities=dump({}),complete=True)
    evidence=N(account=account,model=None,underlying=None,market=N(quotes=[N(as_of=stamp)],model_dump=lambda **kwargs:dict(quotes=[])),metrics=dump(dict(incremental_max_loss_cash='100')),policy=dump({}),evidence_hash='f'*64,evaluated_at=stamp,expires_at=stamp)
    request=N(command_id='fixture-option-order',spec=N(legs=[N(contract=N(underlying='QQQ'))]),model_dump=lambda **kwargs:dict(command_id='fixture-option-order',fixture=True))
    async def frozen(_):return evidence
    risk_owner=N(guardian=N(assessment_gate=risk),evidence=frozen)
    await repo.save_policy(AssessmentPolicy(mode='REQUIRED',timeoutSeconds=45,ttlSeconds=120),2)
    try:await option_assess(risk_owner,request)
    except Exception as error:
     assert os.environ.get('ATI_COPILOT_REAL_CODEX_IMAGE') and getattr(error,'code','') in {'COPILOT_ASSESSMENT_REVIEW','COPILOT_ASSESSMENT_BLOCK','COPILOT_ASSESSMENT_UNKNOWN'}
    option_pre=(await repo.order_results('fixture-option-order','fixture-option-order'))[0]
    assert option_pre['result']['result'] in ({'PASS','REVIEW','BLOCK','UNKNOWN'} if os.environ.get('ATI_COPILOT_REAL_CODEX_IMAGE') else {'PASS'})
    await option_assess(risk_owner,request,event_type='ORDER_EVENT',event_key='native-fixture-fill',order_ids=[103],event_data=dict(fillId='fixture-native-fill',quantity=1,price='1.00',sourceAt=stamp))
    await asyncio.gather(*risk.tasks)
    assert len(await repo.order_results(103,'fixture-option-order'))==2
    assert len(calls)==5 and all(call['evidence']['executionAuthority'] is False for call in calls)
    await orders.close();await risk.close()
    print(json.dumps(dict(mainFlows=['ORDER_INTENT','ORDER_SUBMITTED','FILL','OPTIONS_ORDER_INTENT','OPTIONS_FILL'],modelCalls=len(calls),realCodex=bool(os.environ.get('ATI_COPILOT_REAL_CODEX_IMAGE')),database='isolated-mariadb',ordersSubmittedToBroker=0,decisions=[dict(result=item['result']['result'],reasonCodes=item['result']['reasonCodes']) for identity,reference in [(101,'fixture-intent'),(102,'fixture-post'),(103,'fixture-option-order')] for item in await repo.order_results(identity,reference)])))
 with caplog.at_level('INFO'):asyncio.run(check())
 assert any(record.message=='copilot.assessment.completed' for record in caplog.records)
