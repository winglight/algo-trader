"""Real native SPEC import and durable unknown-result recovery, no deployments."""
import asyncio
import json
from uuid import uuid4
import pytest
from fastapi import HTTPException
from ati_shared_sdk.common.historical_runtime.local_example import create_example
from src.copilot_service.compiler import compile_workflow
from src.strategy_spec_service.repository import StrategySpecRepository
from src.strategy_spec_service.service import StrategySpecService
from src.strategy_spec_service.copilot_adoption import AdoptCandidate,NativeCandidateAdopter
from tests.mariadb_fixture import isolated_database


@pytest.mark.integration
def test_native_adoption_recovers_lost_receipt_without_duplicate_import(tmp_path):
    root=tmp_path/'synthetic'
    create_example(root)
    workflow=json.loads((root/'workflow.json').read_text())
    compiled=compile_workflow(workflow)
    assert compiled['adoptionEligible']
    payload=AdoptCandidate(requestId='fixture-adopt',candidateId=uuid4().hex,version=1,versionHash='a'*64,
        normalizedSpec=compiled['normalizedSpec'],productBinding={})
    async def check():
        async with isolated_database() as db:
            repo=StrategySpecRepository(db.session_factory())
            await repo.ensure_compat_schema()
            service=StrategySpecService(repository=repo,require_bundle_signature=True,bundle_signature_secret='')
            native=NativeCandidateAdopter(service)
            actual=service.create_package_from_spec
            calls=[]
            async def lost_receipt(request):
                calls.append(request)
                await actual(request)
                raise RuntimeError('Synthetic receipt lost after native commit')
            service.create_package_from_spec=lost_receipt
            with pytest.raises(HTTPException) as first:
                await asyncio.wait_for(native.adopt(payload,'local-owner'),10)
            assert first.value.status_code==503
            assert first.value.detail['code']=='COPILOT_ADOPTION_OUTCOME_UNKNOWN'
            recovered=await asyncio.wait_for(native.adopt(payload,'local-owner'),10)
            assert recovered['packageId']>0 and recovered['versionId']>0
            assert recovered['deploymentCreated'] is False and recovered['executionAuthority'] is False
            assert len(calls)==1
            assert await native.adopt(payload,'local-owner')==recovered
            # A second HTTP request ID for this same immutable candidate is also
            # the same native adoption, never a second package/version import.
            assert await native.adopt(payload.model_copy(update={'request_id':'another-key'}),'local-owner')==recovered
            with pytest.raises(HTTPException) as conflict:
                await native.adopt(payload.model_copy(update={'version_hash':'b'*64}),'local-owner')
            assert conflict.value.status_code==409
            assert (await repo.fetch_one('SELECT COUNT(*) AS count FROM strategy_packages'))['count']==1
            assert (await repo.fetch_one('SELECT COUNT(*) AS count FROM strategy_package_versions'))['count']==1
            assert (await repo.fetch_one('SELECT COUNT(*) AS count FROM strategy_deployments'))['count']==0
            bundle=await repo.get_version_bundle(recovered['versionId'])
            assert bundle.manifest.metadata['origin']=='LOCAL_USER'
            assert bundle.manifest.metadata['platformCertified'] is False
            assert bundle.normalized_spec.spec_hash==payload.normalized_spec.spec_hash
    asyncio.run(check())


@pytest.mark.integration
def test_copilot_http_generation_and_explicit_native_adoption(tmp_path,monkeypatch):
    from copy import deepcopy
    from datetime import datetime,timezone
    import httpx
    from fastapi import FastAPI
    from ati_shared_sdk.common.product_access import ProductAccess
    from ati_shared_sdk.common.http_security import AuthenticatedUser,verify_token,create_access_token
    from src.strategy_spec_service.copilot_adoption import router
    from src.copilot_service.application import create_app
    from src.copilot_service.authorization import ProductAuthority
    from src.copilot_service.repository import CopilotRepository
    from src.copilot_service.service import CopilotService
    from src.copilot_service.native_spec import NativeSpecClient
    from tests.test_copilot_service_mariadb import state_fixture
    state=state_fixture(monkeypatch)
    root=tmp_path/'synthetic-http'
    create_example(root)
    workflow=json.loads((root/'workflow.json').read_text())
    class Ai:
        async def complete(self,**kwargs):return deepcopy(workflow)
    async def check():
        async with isolated_database() as db:
            repository=StrategySpecRepository(db.session_factory())
            await repository.ensure_compat_schema()
            native_app=FastAPI()
            native_app.state.auth_optional=False
            native_app.state.strategy_spec_service=StrategySpecService(repository=repository,require_bundle_signature=True,bundle_signature_secret='')
            native_app.state.copilot_product_access=ProductAccess(lambda:deepcopy(state))
            @native_app.middleware('http')
            async def native_identity(request,call_next):
                token=request.headers.get('authorization','').removeprefix('Bearer ')
                if token:
                    claims=verify_token(token,'fixture-secret')
                    request.state.user=AuthenticatedUser(claims['sub'],tuple(claims.get('roles',[])),datetime.fromtimestamp(claims['iat'],timezone.utc),datetime.fromtimestamp(claims['exp'],timezone.utc))
                return await call_next(request)
            native_app.include_router(router)
            async def resolve():return 'http://native-spec'
            native=NativeSpecClient(resolve,'fixture-secret',transport=httpx.ASGITransport(app=native_app))
            repo=CopilotRepository(db.session_factory())
            service=CopilotService(repo,Ai(),ProductAuthority(lambda:deepcopy(state)),native=native,concurrency=1)
            app=create_app(service,jwt_secret='fixture-secret')
            token=create_access_token('local-owner',secret='fixture-secret',expire_minutes=10,roles=['admin'])
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://copilot',headers={'Authorization':'Bearer '+token}) as client:
                    session=(await client.post('/copilot/sessions/resolve',json={'scope':{'domain':'chart','instrument':'QQQ'}})).json()['id']
                    async def execute(path,body):
                        async with service.listen(session) as queue:
                            response=await client.post(path,json=body)
                            assert response.status_code==202,response.text
                            while True:
                                rows=(await client.get('/copilot/sessions/'+session+'/messages')).json()['items']
                                turn=next(item for item in rows if item['id']==response.json()['id'])
                                if turn['state'] not in {'queued','running'}:
                                    assert turn['state']=='completed',turn
                                    return turn
                                await asyncio.wait_for(queue.get(),5)
                    generated=await execute('/copilot/sessions/'+session+'/turns',dict(requestId='fixture-generate',feature='strategy.generate',text='Synthetic validation strategy'))
                    artifact=(await client.get('/copilot/artifacts/'+generated['id'])).json()
                    assert artifact['adoptionEligible']
                    assert (await repository.fetch_one('SELECT COUNT(*) AS count FROM strategy_packages'))['count']==0,'Generation does not import'
                    path='/copilot/artifacts/'+generated['id']+'/adopt'
                    adoption=dict(requestId='fixture-adopt',version=1,versionHash=artifact['versionHash'])
                    result=await execute(path,adoption)
                    assert result['result']['packageId']>0 and result['result']['versionId']>0
                    again=await execute(path,dict(adoption,requestId='explicit-recovery'))
                    assert again['result']==result['result']
                    assert (await repository.fetch_one('SELECT COUNT(*) AS count FROM strategy_package_versions'))['count']==1
                    assert (await repository.fetch_one('SELECT COUNT(*) AS count FROM strategy_deployments'))['count']==0
                    state['runtime_lease']['license_status']='revoked'
                    assert (await client.post(path,json=dict(adoption,requestId='after-revoke'))).status_code==403
    asyncio.run(check())
