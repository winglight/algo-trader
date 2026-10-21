import importlib.util
from pathlib import Path

import httpx
import pytest

spec = importlib.util.spec_from_file_location('broker_mcp_test', Path(__file__).parents[2]/'scripts/mcp/broker_tools.py')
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


@pytest.mark.parametrize('args',[dict(profile_id='../live'),dict(profile_id='paper',url='http://evil')])
def test_closed_arguments_prevent_arbitrary_gateway_access(args):
    with pytest.raises(ValueError):
        broker.checked_arguments('local_broker_funds',args)
