"""Real same-DB API/worker/outbox tests; synthetic inference, no trading writes."""
import asyncio,json,time
from copy import deepcopy
import httpx,pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization
from ati_shared_sdk.common.product_grants import encode,sign_grant
from ati_shared_sdk.common.http_security import create_access_token
from src.copilot_service.authorization import ProductAuthority
from src.copilot_service.repository import CopilotRepository
from src.copilot_service.service import CopilotService
from src.copilot_service.application import create_app
from tests.mariadb_fixture import isolated_database


def state_fixture(monkeypatch):
    key=Ed25519PrivateKey.generate()
    private=encode(key.private_bytes(serialization.Encoding.Raw,serialization.PrivateFormat.Raw,serialization.NoEncryption()))
    public=encode(key.public_key().public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw))
    monkeypatch.setenv('ATI_PRODUCT_GRANT_PUBLIC_KEYS',json.dumps({'fixture':public}))
    clock=int(time.time())
    grant=sign_grant(dict(iss='ati-cloud-platform',aud='ati-local-products',installationId='fixture-install',environmentId='env',
        tenantId='tenant',userId='cloud-user',leaseId='lease',bindingGeneration='generation',iat=clock,nbf=clock,exp=clock+600,
        features={'copilot':True,'options':False}),private_key=private,key_id='fixture')
    return dict(install_id='fixture-install',environment_id='env',license_state='active',runtime_lease=dict(
        tenant_id='tenant',user_id='cloud-user',cloud_lease_id='lease',binding_generation='generation',license_status='active',product_grant=grant))


class FakeAi:
    def __init__(self):self.calls=[]
    async def complete(self,**kwargs):
        self.calls.append(kwargs)
        if kwargs.get('purpose')=='copilot.chat':
            return dict(answer='Synthetic response',missingInputs=['live market data'])
        return dict(name='Synthetic draft',entryWorkflow=False,nodes=[dict(nodeId='bars',type='input.market_bars',title='Bars',config=dict(symbol='AAPL',timeframe='1d'))],outputNodeId='bars')


@pytest.mark.integration
def test_recommendation_settings_are_owner_scoped_and_frozen_at_turn_acceptance(monkeypatch):
    state = state_fixture(monkeypatch)

    async def check():
        async with isolated_database() as db:
            repo = CopilotRepository(db.session_factory())
            app = create_app(CopilotService(repo, FakeAi(), ProductAuthority(lambda: deepcopy(state))),
                             jwt_secret='fixture-secret')
            token = create_access_token('local-user', secret='fixture-secret', roles=['reader'], expire_minutes=10)
            path = '/copilot/recommendation-settings'
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url='http://copilot',
                headers={'Authorization': 'Bearer ' + token},
            ) as client:
                assert (await client.get(path)).json() == {'minimumRewardRisk': '2', 'revision': 0}
                for invalid in ('0', '1.401', '10000', 'NaN'):
                    assert (await client.post(path, json={'minimumRewardRisk': invalid, 'expectedRevision': 0})).status_code == 422
                saved = await client.post(path, json={'minimumRewardRisk': '1.40', 'expectedRevision': 0})
                assert saved.json() == {'minimumRewardRisk': '1.4', 'revision': 1}
                conflict = await client.post(path, json={'minimumRewardRisk': '3', 'expectedRevision': 0})
                assert conflict.status_code == 409
                assert conflict.json()['detail']['code'] == 'COPILOT_RECOMMENDATION_SETTINGS_CONFLICT'
                other = create_access_token('other-user', secret='fixture-secret', roles=['reader'], expire_minutes=10)
                assert (await client.get(path, headers={'Authorization': 'Bearer ' + other})).json()['minimumRewardRisk'] == '2'

                resolved = await client.post('/copilot/sessions/resolve', json={'scope': {'domain': 'chart', 'instrument': 'MNQ'}})
                turns = '/copilot/sessions/' + resolved.json()['id'] + '/turns'
                request = {'requestId': 'frozen-policy', 'text': 'Analyze the chart.'}
                assert (await client.post(turns, json={**request, '_minimumRewardRisk': '0.01'})).status_code == 422
                accepted = await client.post(turns, json=request)
                assert accepted.status_code == 202
                assert (await client.post(path, json={'minimumRewardRisk': '3', 'expectedRevision': 1})).json() == {
                    'minimumRewardRisk': '3', 'revision': 2}
                assert (await client.post(turns, json=request)).json()['duplicate'] is True
                stored = await repo.fetch_one('SELECT input_json FROM copilot_turns WHERE id=?', (accepted.json()['id'],))
                assert json.loads(stored['input_json'])['_minimumRewardRisk'] == '1.4'
    asyncio.run(check())


@pytest.mark.integration
def test_recent_chats_are_real_owner_scoped_and_new_chat_resolves_idempotently(monkeypatch):
    state=state_fixture(monkeypatch)
    async def check():
        async with isolated_database() as db:
            repo=CopilotRepository(db.session_factory())
            authority=ProductAuthority(lambda:deepcopy(state))
            service=CopilotService(repo,FakeAi(),authority)
            app=create_app(service,jwt_secret='fixture-secret')
            token=create_access_token('local-user',secret='fixture-secret',roles=['admin'],expire_minutes=10)
            async with app.router.lifespan_context(app),httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://copilot',headers={'Authorization':'Bearer '+token}) as client:
                original=(await client.post('/copilot/sessions/resolve',json={'scope':{'domain':'chart','instrument':'QQQ'}})).json()
                assert (await client.post('/copilot/sessions/'+original['id']+'/turns',
                    json={'requestId':'first-chat-turn','text':'First chat'})).status_code==202
                scope=dict(domain='chart',instrument='QQQ',conversationId='explicit-new-chat-fixture')
                created=(await client.post('/copilot/sessions/resolve',json={'scope':scope})).json()
                assert created['id']!=original['id']
                assert (await client.post('/copilot/sessions/resolve',json={'scope':scope})).json()['id']==created['id']
                listing=await client.get('/copilot/sessions');assert listing.status_code==200
                assert {item['id'] for item in listing.json()['items']}=={created['id'],original['id']}
                assert next(item for item in listing.json()['items'] if item['id']==created['id'])['scope']==scope
                latest=await client.get('/copilot/sessions?limit=1&has_activity=true')
                assert [item['id'] for item in latest.json()['items']]==[original['id']]
                other=create_access_token('other-user',secret='fixture-secret',roles=['admin'],expire_minutes=10)
                assert (await client.get('/copilot/sessions',headers={'Authorization':'Bearer '+other})).json()['items']==[]
                assert (await client.get('/copilot/sessions?limit=51')).status_code==422
                state['runtime_lease']['license_status']='revoked'
                assert len((await client.get('/copilot/sessions')).json()['items'])==2
    asyncio.run(check())


@pytest.mark.integration
def test_frozen_native_context_survives_invalid_model_citations_and_is_owner_scoped(monkeypatch):
    from src.copilot_service.context import NativeContextClient
    state=state_fixture(monkeypatch)
    calls=[]
    def native(request):
        calls.append(request)
        if request.url.path=='/market/price/latest':return httpx.Response(200,json={'price':'100','timestamp':'2026-11-12T00:00:00Z'})
        return httpx.Response(503)
    async def resolve():return 'http://core'
    class InvalidAi(FakeAi):
        async def complete(self,**kwargs):
            self.calls.append(kwargs)
            return dict(answer='Synthetic unsupported assertion',evidenceRefs=['invented-reference'])
    async def check():
        async with isolated_database() as db:
            repo=CopilotRepository(db.session_factory())
            authority=ProductAuthority(lambda:deepcopy(state))
            ai=InvalidAi()
            service=CopilotService(repo,ai,authority,context=NativeContextClient(resolve,'fixture-secret',transport=httpx.MockTransport(native)))
            app=create_app(service,jwt_secret='fixture-secret')
            token=create_access_token('local-user',secret='fixture-secret',roles=['reader'],expire_minutes=10)
            async with app.router.lifespan_context(app),httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://copilot',headers={'Authorization':'Bearer '+token}) as client:
                original_scope={'domain':'chart','instrument':'QQQ','timeframe':'5m','deploymentId':42}
                session=(await client.post('/copilot/sessions/resolve',json={'scope':original_scope})).json()['id']
                async with service.listen(session) as notifications:
                    accepted=await client.post('/copilot/sessions/'+session+'/turns',json={
                        'requestId':'bad-reference','text':'Explain current context',
                        'analysisContext':{'instrument':'spy','timeframe':'15m'},
                    })
                    assert accepted.status_code==202,accepted.text
                    while True:
                        await asyncio.wait_for(notifications.get(),5)
                        row=(await client.get('/copilot/sessions/'+session+'/messages')).json()['items'][0]
                        if row['state']=='failed':break
                assert row['errorCode']=='COPILOT_OUTPUT_EVIDENCE_INVALID' and row['result'] is None
                assert row['contextId']==accepted.json()['id']
                snapshot=(await client.get('/copilot/contexts/'+row['contextId'])).json()
                assert snapshot['scope']=={'domain':'chart','instrument':'SPY','timeframe':'15m'}
                assert all(request.url.params['symbol']=='SPY' for request in calls)
                assert {request.url.params['timeframe'] for request in calls if 'timeframe' in request.url.params}=={'15m'}
                assert (await client.post('/copilot/sessions/resolve',json={'scope':original_scope})).json()['id']==session
                assert snapshot['parts'][0]['data']['timestamp']=='2026-11-12T00:00:00Z'
                assert 'MARKET_NEWS_UNAVAILABLE' in snapshot['missingInputs']
                assert json.loads(ai.calls[0]['prompt'])['evidenceSnapshot']==snapshot
                assert len(calls)==5 and len(ai.calls)==2
                # One bounded output repair reuses the frozen evidence; it
                # must neither recapture market context nor invent a source.
                assert json.loads(ai.calls[1]['prompt'])['evidenceSnapshot']==snapshot
                assert ai.calls[1]['request_id']=='bad-reference:repair:1'
                stranger=create_access_token('other-user',secret='fixture-secret',roles=['admin'],expire_minutes=10)
                assert (await client.get('/copilot/contexts/'+row['contextId'],headers={'Authorization':'Bearer '+stranger})).status_code==404
                state['runtime_lease']['license_status']='revoked'
                assert (await client.get('/copilot/contexts/'+row['contextId'])).json()==snapshot
                assert (await client.post('/copilot/sessions/'+session+'/turns',json={'requestId':'revoked','text':'new work'})).status_code==403
    asyncio.run(check())


@pytest.mark.integration
def test_sessions_jobs_artifacts_isolation_and_revocation(monkeypatch):
    state=state_fixture(monkeypatch)
    async def check():
        async with isolated_database() as db:
            repo=CopilotRepository(db.session_factory())
            authority=ProductAuthority(lambda:deepcopy(state))
            ai=FakeAi()
            service=CopilotService(repo,ai,authority,concurrency=1)
            app=create_app(service,jwt_secret='fixture-secret')
            token=create_access_token('local-user',secret='fixture-secret',roles=['admin'],expire_minutes=10)
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://copilot',headers={'Authorization':'Bearer '+token}) as client:
                    denied=await client.post('/copilot/sessions/resolve',json={'scope':{'domain':'options.chain','instrument':'synthetic'}})
                    assert denied.status_code==403 and denied.json()['detail']['code']=='PRODUCT_NOT_ENTITLED'
                    resolved=await client.post('/copilot/sessions/resolve',json={'scope':{'domain':'chart','instrument':'synthetic'}})
                    assert resolved.status_code==200,resolved.text
                    assert resolved.json()['authorized'] is True and resolved.json()['canAdopt'] is False
                    identity=resolved.json()['id']
                    assert (await client.post('/copilot/sessions/resolve',json={'scope':{'domain':'chart','instrument':'synthetic'}})).json()['id']==identity
                    async def request(request_id,feature):
                        async with service.listen(identity) as notifications:
                            accepted=await client.post('/copilot/sessions/'+identity+'/turns',json={'requestId':request_id,'text':'Synthetic request','feature':feature})
                            assert accepted.status_code==202,accepted.text
                            while True:
                                await asyncio.wait_for(notifications.get(),5)
                                history=(await client.get('/copilot/sessions/'+identity+'/messages')).json()['items']
                                current=next(item for item in history if item['id']==accepted.json()['id'])
                                if current['state'] in {'completed','failed'}:break
                            assert current['state']=='completed',current
                            return accepted,current
                    accepted,current=await request('chat-request','chat')
                    assert current['result']['answer']=='Synthetic response'
                    assert current['requestId']=='chat-request'
                    duplicate=await client.post('/copilot/sessions/'+identity+'/turns',json={'requestId':'chat-request','text':'Synthetic request','feature':'chat'})
                    assert duplicate.json()['duplicate'] and len(ai.calls)==1
                    assert (await client.post('/copilot/sessions/'+identity+'/turns',json={'requestId':'chat-request','text':'changed'})).status_code==409
                    accepted,current=await request('draft-request','strategy.generate')
                    artifact=await client.get('/copilot/artifacts/'+accepted.json()['id'])
                    assert artifact.status_code==200 and artifact.json()['state']=='valid_candidate'
                    assert artifact.json()['executionAuthority'] is False
                    path='/copilot/artifacts/'+accepted.json()['id']
                    original=artifact.json()
                    assert original['version']==1 and original['currentVersion']==1
                    edit_a=dict(requestId='edit-a',expectedVersion=1,workflow=dict(original['workflow'],name='Synthetic edit A'))
                    edit_b=dict(requestId='edit-b',expectedVersion=1,workflow=dict(original['workflow'],name='Synthetic edit B'))
                    competing=await asyncio.gather(client.post(path+'/versions',json=edit_a),client.post(path+'/versions',json=edit_b))
                    assert sorted(reply.status_code for reply in competing)==[200,409]
                    winner=next(index for index,reply in enumerate(competing) if reply.status_code==200)
                    body=(edit_a,edit_b)[winner]
                    saved=competing[winner].json()
                    assert saved['version']==2 and saved['diff']
                    repeated=await client.post(path+'/versions',json=body)
                    assert repeated.status_code==200 and repeated.json()['versionHash']==saved['versionHash']
                    assert (await client.post(path+'/versions',json=dict(body,workflow=dict(body['workflow'],name='Conflicting payload')))).status_code==409
                    retained=(await client.get(path+'?version=1')).json()
                    assert retained['workflow']==original['workflow'] and retained['versionHash']==original['versionHash']
                    invalid=dict(original['workflow'],nodes=[dict(nodeId='unsupported',type='unsupported.native.node',title='Invalid')])
                    rejected=await client.post(path+'/versions',json=dict(requestId='invalid-edit',expectedVersion=2,workflow=invalid))
                    assert rejected.status_code==200 and rejected.json()['state']=='invalid_candidate'
                    assert len(ai.calls)==2,'Candidate edits validate locally without another model request'
                    await repo.ensure_schema()
                    assert len((await client.get(path)).json()['versions'])==3,'Migration never replaces candidate history'
                    stranger=create_access_token('other-local-user',secret='fixture-secret',roles=['admin'],expire_minutes=10)
                    assert (await client.get('/copilot/artifacts/'+accepted.json()['id'],headers={'Authorization':'Bearer '+stranger})).status_code==404
                    state['runtime_lease']['license_status']='revoked'
                    denied=await client.post('/copilot/sessions/'+identity+'/turns',json={'requestId':'denied','text':'new work'})
                    assert denied.status_code==403
                    assert (await client.get('/copilot/sessions/'+identity+'/messages')).status_code==200
                    retained_session=await client.post('/copilot/sessions/resolve',json={'scope':{'domain':'chart','instrument':'synthetic'}})
                    assert retained_session.status_code==200,retained_session.text
                    assert retained_session.json()['id']==identity
                    assert retained_session.json()['authorized'] is False and retained_session.json()['canAdopt'] is False
                    events=await repo.events((await authority.authorize('local-user'))['owner'],identity,0)
                    assert events[-1]['type']=='candidate.version.saved'
                    assert [event['sequence'] for event in events]==list(range(1,len(events)+1))
                    assert all('_principal' not in item['input'] for item in (await repo.history((await authority.authorize('local-user'))['owner'],identity)))
    asyncio.run(check())


@pytest.mark.integration
def test_sse_disconnect_does_not_cancel_work_and_reconnect_replays(monkeypatch):
    import socket
    import uvicorn
    state=state_fixture(monkeypatch)
    async def check():
        async with isolated_database() as db:
            class HeldAi(FakeAi):
                def __init__(self):
                    super().__init__()
                    self.started=asyncio.Event()
                    self.release=asyncio.Event()
                async def complete(self,**kwargs):
                    self.started.set()
                    await self.release.wait()
                    return await super().complete(**kwargs)
            ai=HeldAi()
            repo=CopilotRepository(db.session_factory())
            authority=ProductAuthority(lambda:deepcopy(state))
            service=CopilotService(repo,ai,authority,concurrency=1)
            app=create_app(service,jwt_secret='fixture-secret')
            server=uvicorn.Server(uvicorn.Config(app,log_config=None,access_log=False,lifespan='on'))
            sock=socket.socket()
            sock.bind(('127.0.0.1',0))
            sock.listen(128)
            server_task=asyncio.create_task(server.serve(sockets=[sock]))
            try:
                async with asyncio.timeout(5):
                    while not server.started:
                        if server_task.done():await server_task
                        await asyncio.sleep(.01)
                token=create_access_token('local-user',secret='fixture-secret',roles=['admin'],expire_minutes=10)
                async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{sock.getsockname()[1]}',headers={'Authorization':'Bearer '+token},timeout=5) as client:
                    identity=(await client.post('/copilot/sessions/resolve',json={'scope':{'domain':'sse-fixture'}})).json()['id']
                    accepted=await client.post('/copilot/sessions/'+identity+'/turns',json={'requestId':'stream-fixture','text':'Synthetic request'})
                    assert accepted.status_code==202
                    await asyncio.wait_for(ai.started.wait(),5)
                    cursor=0
                    async with client.stream('GET','/copilot/sessions/'+identity+'/events') as stream:
                        assert stream.status_code==200
                        async for line in stream.aiter_lines():
                            if line.startswith('id: '):cursor=int(line[4:])
                            if line.startswith('data: ') and json.loads(line[6:])['type']=='turn.started':break
                    assert cursor>0
                    async with service.listen(identity) as notifications:
                        ai.release.set()
                        while True:
                            await asyncio.wait_for(notifications.get(),5)
                            rows=await repo.history((await authority.authorize('local-user'))['owner'],identity)
                            if rows[0]['state']=='completed':break
                    assert len(ai.calls)==1
                    replay=[]
                    async with client.stream('GET','/copilot/sessions/'+identity+'/events',headers={'Last-Event-ID':str(cursor)}) as stream:
                        async for line in stream.aiter_lines():
                            if line.startswith('data: '):
                                replay.append(json.loads(line[6:]))
                                if replay[-1]['type']=='turn.completed':break
                    assert all(event['sequence']>cursor for event in replay)
                    assert replay[-1]['payload']['state']=='completed'
            finally:
                server.should_exit=True
                await asyncio.wait_for(server_task,10)
                sock.close()
    asyncio.run(check())
