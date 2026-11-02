import importlib.util
from pathlib import Path

import httpx
import pytest

spec = importlib.util.spec_from_file_location('broker_mcp_test', Path(__file__).parents[2]/'scripts/run/mcp/broker_tools.py')
broker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(broker)


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['live','current_changed','disabled','unconfigured'])
async def test_switch_rejects_wrong_or_unready_scope_before_activation(change):
    requests=[]
    def handler(request):
        requests.append(request)
        profile=dict(profile_id='ibkr_paper', environment='LIVE' if change=='live' else 'PAPER',
            enabled=change!='disabled', installed=True, configured=change!='unconfigured')
        return httpx.Response(200,json=dict(active_profile_id='other' if change=='current_changed' else 'alpaca_paper', profiles=[profile]))
    async with httpx.AsyncClient(base_url='http://test',transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValueError):
            await broker.call(client,'local_broker_activate_paper',dict(profile_id='ibkr_paper',expected_current_profile_id='alpaca_paper',idempotency_key='original-key'))
    assert [r.method for r in requests]==['GET']


@pytest.mark.asyncio
async def test_authorized_switch_uses_original_gateway_key_and_durable_receipt():
    requests=[]
    def handler(request):
        requests.append(request)
        if request.method=='GET':
            return httpx.Response(200,json=dict(active_profile_id='alpaca_paper',profiles=[dict(profile_id='ibkr_paper',environment='PAPER',enabled=True,installed=True,configured=True)]))
        assert request.url.path=='/runtime/broker-accounts/ibkr_paper/activate'
        assert request.headers['Idempotency-Key']=='original-key'
        return httpx.Response(202,json=dict(operation_id='durable',status='preflight'))
    async with httpx.AsyncClient(base_url='http://test',transport=httpx.MockTransport(handler)) as client:
        result=await broker.call(client,'local_broker_activate_paper',dict(profile_id='ibkr_paper',expected_current_profile_id='alpaca_paper',idempotency_key='original-key'))
    assert result['structuredContent']['data']['operation_id']=='durable'
    assert len(requests)==2


@pytest.mark.asyncio
async def test_inventory_returns_summaries_without_configuration_or_secrets():
    async with httpx.AsyncClient(base_url='http://test',transport=httpx.MockTransport(lambda _:httpx.Response(200,json=dict(
            active_profile_id='paper',profiles=[dict(profile_id='paper',environment='PAPER',config={'secret':'private'},secrets={'token':'private'})])))) as client:
        result=await broker.call(client,'local_broker_profiles',{})
    assert result['structuredContent']['data']['profiles']==[dict(profile_id='paper',environment='PAPER')]


@pytest.mark.asyncio
async def test_dependency_health_reads_only_fixed_native_endpoints_and_preserves_unhealthy_response():
    requests=[]
    def handler(request):
        requests.append(request)
        return httpx.Response(503 if request.url.host=='risk-service' else 200,
            json={'status':'unhealthy' if request.url.host=='risk-service' else 'ok'})
    async with httpx.AsyncClient(base_url='http://test',transport=httpx.MockTransport(handler)) as client:
        result=await broker.call(client,'local_broker_dependency_health',{})
    assert {(r.url.host,r.url.port,r.url.path,r.method) for r in requests}=={
        (name+'-service',port,'/healthz','GET') for name,port in
        [('account',8100),('orders',8101),('market-data',8102),('risk',8103),('strategy-spec',8114)]}
    assert result['structuredContent']['data']['risk']==dict(http_status=503,health={'status':'unhealthy'})


@pytest.mark.asyncio
async def test_blocked_switch_exposes_only_bounded_running_deployment_summaries():
    paths=[]
    def handler(request):
        paths.append(request.url.path)
        if request.url.path.startswith('/runtime/'):
            return httpx.Response(200,json=dict(status='blocked',blockers=[dict(code='broker_switch_deployment_running')]))
        return httpx.Response(200,json=dict(items=[dict(deploymentId=i,status='running',packageName='Paper '+str(i),
            definition={'private':'not-a-summary'},credentials={'secret':'hidden'}) for i in range(25)]
            +[dict(id=99,status='stopped')]))
    async with httpx.AsyncClient(base_url='http://test',transport=httpx.MockTransport(handler)) as client:
        result=await broker.call(client,'local_broker_switch',dict(operation_id='switch'))
    value=result['structuredContent']['data']
    assert paths==['/runtime/broker-adapter-switches/switch','/spec/deployments']
    assert value['running_deployments_total']==25 and value['running_deployments_truncated']
    assert len(value['running_deployments'])==20
    assert value['running_deployments'][0]==dict(deploymentId=0,status='running',packageName='Paper 0')


@pytest.mark.asyncio
async def test_unavailable_deployment_details_preserve_original_switch_outcome():
    def handler(request):
        if request.url.path.startswith('/runtime/'):
            return httpx.Response(200,json=dict(operation_id='switch',status='blocked',
                blockers=[dict(code='broker_switch_deployment_running')]))
        return httpx.Response(503)
    async with httpx.AsyncClient(base_url='http://test',transport=httpx.MockTransport(handler)) as client:
        result=await broker.call(client,'local_broker_switch',dict(operation_id='switch'))
    value=result['structuredContent']['data']
    assert value['operation_id']=='switch' and value['status']=='blocked'
    assert value['running_deployments_available'] is False


@pytest.mark.parametrize('args',[dict(profile_id='../live'),dict(profile_id='paper',url='http://evil')])
def test_closed_arguments_prevent_arbitrary_gateway_access(args):
    with pytest.raises(ValueError):
        broker.checked_arguments('local_broker_funds',args)


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['live', 'current_changed', 'package_changed', 'version_changed'])
async def test_stop_rejects_changed_authorized_scope(change):
    requests=[]
    def handler(request):
        requests.append(request)
        if request.url.path == '/runtime/broker-adapters':
            return httpx.Response(200,json=dict(active_profile_id='other' if change=='current_changed' else 'ibkr_paper',
                profiles=[dict(profile_id='ibkr_paper',environment='LIVE' if change=='live' else 'PAPER')]))
        return httpx.Response(200,json=dict(deploymentId=25,packageId=99 if change=='package_changed' else 21,
            versionId=99 if change=='version_changed' else 56,status='running'))
    async with httpx.AsyncClient(base_url='http://test',transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValueError):
            await broker.call(client,'local_broker_stop_paper_deployment',dict(deployment_id='25',
                expected_package_id='21',expected_version_id='56',expected_current_profile_id='ibkr_paper'))
    assert all(r.method=='GET' for r in requests)


@pytest.mark.asyncio
@pytest.mark.parametrize('already_stopped,partial', [(False,False), (True,False), (True,True)])
async def test_stop_uses_native_control_and_reads_result_without_repeating_stopped_deployment(already_stopped, partial):
    requests=[]
    stopped=already_stopped and not partial
    def handler(request):
        nonlocal stopped
        requests.append(request)
        if request.url.path == '/runtime/broker-adapters':
            return httpx.Response(200,json=dict(active_profile_id='ibkr_paper',
                profiles=[dict(profile_id='ibkr_paper',environment='PAPER')]))
        if request.method=='POST':
            assert request.url.path=='/spec/deployments/25/stop'
            stopped=True
        return httpx.Response(200,json=dict(deploymentId=25,packageId=21,versionId=56,
            status='stopped' if stopped or partial else 'running',runtimeState={'status':'stopped' if stopped else 'running'}))
    async with httpx.AsyncClient(base_url='http://test',transport=httpx.MockTransport(handler)) as client:
        result=await broker.call(client,'local_broker_stop_paper_deployment',dict(deployment_id='25',
            expected_package_id='21',expected_version_id='56',expected_current_profile_id='ibkr_paper'))
    assert result['structuredContent']['data']['status']=='stopped'
    assert sum(r.method=='POST' for r in requests)==(0 if already_stopped and not partial else 1)
