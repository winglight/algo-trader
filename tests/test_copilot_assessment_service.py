"""Real MariaDB + private HTTP admission; only synthetic native/model peers."""
import asyncio
from copy import deepcopy
from datetime import datetime,timezone
import json
from types import SimpleNamespace
import httpx
import pytest
from ati_shared_sdk.common.copilot_assessments import AssessmentRepository,AssessmentPolicy,AssessmentError,NativeAssessmentGate
from ati_shared_sdk.common.http_security import verify_token
from src.ai_provider.provider import LocalLlmProviderStore,LocalLlmProviderWrite
from src.copilot_service.application import create_app
from src.copilot_service.assessment_evidence import AssessmentEvidence
from src.copilot_service.assessments import AssessmentService
from tests.mariadb_fixture import isolated_database


@pytest.mark.integration
def test_native_assessment_is_tools_off_deduplicated_bound_to_source_and_invalidated_before_admission():
    async def check():
        async with isolated_database() as db:
            repo=AssessmentRepository(db.session_factory())
            await repo.execute('CREATE TABLE config(config_key VARCHAR(255) PRIMARY KEY,config_value LONGTEXT COLLATE utf8mb4_bin,description TEXT)')
            await repo.ensure_schema()
            policy=await repo.save_policy(AssessmentPolicy(mode='REQUIRED'),0)
            providers=LocalLlmProviderStore(db.session_factory(),encryption_secret='fixture')
            await providers.save(LocalLlmProviderWrite(providerType='local_agent',baseUrl='local-agent://installed',model='codex',expectedRevision=0))
            binding={field:'fixture-'+field for field in ('installationId','environmentId','tenantId','userId','leaseId','bindingGeneration')}
            class Authority:
                async def authorize(self,username,*,write=False,products=()):
                    assert username=='system:orders' and write and products==('copilot',)
                    return dict(owner='a'*64,binding=deepcopy(binding))
            now=datetime.now(timezone.utc).isoformat();price=100;degraded=False;model_kind='valid';model_calls=[];reads=[]
            def native(request):
                reads.append(request)
                claims=verify_token(request.headers['authorization'].removeprefix('Bearer '),'fixture-jwt-secret')
                assert claims['sub']=='system:orders' and claims['roles']==['admin']
                assert request.method=='GET' and not any(name in request.url.params for name in ['account','broker','broker_account_id','refresh'])
                if request.url.path=='/market/price/latest':return httpx.Response(200,json={'price':price,'timestamp':now})
                if request.url.path=='/account/summary':return httpx.Response(200,json={'account':'fixture-account','updated_at':now,'fields':{},'metrics':{'available_funds':1000}})
                if request.url.path=='/account/positions':return httpx.Response(200,json={'account':'fixture-account','updated_at':now,'positions':[],'count':0},headers={'X-Account-Service-Status':'fixture-source-unavailable'} if degraded else {})
                if request.url.path=='/risk/rules':return httpx.Response(200,json={'items':[]})
                raise AssertionError('Unreviewed evidence route')
            class AI:
                async def complete_with_receipt(self,**kwargs):
                    model_calls.append(kwargs);assert kwargs['purpose']=='copilot.assessment'
                    packet=json.loads(kwargs['prompt']);refs=[part['id'] for part in packet['evidence']['parts']]
                    value=dict(result='PASS',reasonCodes=['MODEL_READ_ONLY_REVIEW'],answer='Native evidence reviewed.',evidenceRefs=refs,facts=[],missingInputs=[],executionAuthority=False)
                    if model_kind=='forged':value['evidenceRefs']=['forged-native-evidence']
                    if model_kind=='numeric':value['answer']='Market price is 123.'
                    if model_kind=='authority':value['executionAuthority']=True
                    return dict(output=value,providerVersion=await repo.provider_version(),providerRevision=(await providers.get()).revision,model='synthetic-model-only')
            async def resolve():return 'http://core'
            evidence=AssessmentEvidence(resolve,'fixture-jwt-secret',transport=httpx.MockTransport(native))
            assessments=AssessmentService(repo,AI(),Authority(),evidence,tokens=json.dumps({'orders':'o'*32,'risk':'r'*32,'options':'x'*32}))
            app=create_app(SimpleNamespace(assessments=assessments),jwt_secret='fixture-jwt-secret')
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://copilot') as client:
                async def evaluate(subject,policy):
                    response=await client.post('/internal/copilot/assessments',headers={'Authorization':'Bearer '+'o'*32},json=dict(eventId=subject['event_id'],subjectVersion=subject['subject_version'],policyRevision=policy.revision))
                    assert response.status_code==200,response.text
                    return response.json()
                async def validate(row):
                    response=await client.post('/internal/copilot/assessments/'+row['id']+'/validate',headers={'Authorization':'Bearer '+'o'*32},json=dict(eventId=row['event_id'],subjectVersion=row['subject_version']))
                    return response.status_code==200 and response.json()['valid'] is True
                async def current_binding():return deepcopy(binding)
                gate=NativeAssessmentGate(repo,'orders',evaluate,validate,binding_reader=current_binding)
                payload=dict(instrument='QQQ',quantity='1',limitPrice='100',nativeSource='synthetic-fixture-only')
                row=await gate.admit('STOCK','native-fixture-intent',payload)
                assert row['result']=='PASS' and len(model_calls)==1
                await gate.validate('STOCK','native-fixture-intent',payload,row)
                repeated=await gate.admit('STOCK','native-fixture-intent',payload)
                assert repeated['id']==row['id'] and len(model_calls)==1
                price=101;assert not await validate(row);price=100
                assert await validate(row)
                body=dict(eventId=row['event_id'],subjectVersion=row['subject_version'],policyRevision=policy.revision)
                for token,expected in [('browser-jwt',401),('x'*32,403),('r'*32,409)]:
                    response=await client.post('/internal/copilot/assessments',headers={'Authorization':'Bearer '+token},json=body)
                    assert response.status_code==expected,response.text
                assert (await client.post('/internal/copilot/assessments',headers={'Authorization':'Bearer '+'o'*32},json={**body,'source':'USER','mode':'OFF','result':'PASS'})).status_code==422
                for kind in ['forged','numeric','authority']:
                    model_kind=kind
                    with pytest.raises(AssessmentError,match='COPILOT_ASSESSMENT_UNKNOWN'):
                        await gate.admit('STOCK','native-'+kind+'-fixture',payload)
                model_kind='valid';before=len(model_calls);degraded=True
                with pytest.raises(AssessmentError,match='COPILOT_ASSESSMENT_UNKNOWN'):
                    await gate.admit('STOCK','native-incomplete-fixture',payload)
                assert len(model_calls)==before,'Incomplete native data must not invoke a model or become a pass'
                degraded=False
                await providers.save(LocalLlmProviderWrite(providerType='local_agent',baseUrl='local-agent://installed',model='claude',expectedRevision=1))
                with pytest.raises(AssessmentError,match='COPILOT_ASSESSMENT_PROVIDER_CHANGED'):
                    await gate.validate('STOCK','native-fixture-intent',payload,row)
                assert not await validate(row)
                binding['bindingGeneration']='changed-fixture-generation'
                response=await client.post('/internal/copilot/assessments',headers={'Authorization':'Bearer '+'o'*32},json=body)
                assert response.status_code==409 and response.json()['detail']['code']=='COPILOT_ASSESSMENT_BINDING_CHANGED'
                assert reads and all(request.url.path in {'/market/price/latest','/account/summary','/account/positions','/risk/rules'} for request in reads)
                assert not await repo.fetch_all("SHOW TABLES LIKE 'orders'"),'These tests create no order ledger or execution'
                await gate.close()
    asyncio.run(check())
