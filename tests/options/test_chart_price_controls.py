import json
from pathlib import Path
from types import SimpleNamespace as N
import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.controls import RepriceRound, RevisePricesRound, validate_reprice_legs
from src.options_service.round_views import control_view

SPEC=json.loads((Path(__file__).parents[3]/'ati-shared-sdk/tests/options/fixtures/golden-lifecycle.json').read_text())['plan']['spec'] if (Path(__file__).parents[3]/'ati-shared-sdk').exists() else json.loads(Path('/app/packages/ati-shared-sdk/tests/options/fixtures/golden-lifecycle.json').read_text())['plan']['spec']

def request(**updates):
    value=dict(context=SPEC['execution_target'],expected_version=1,reason='manual review',group_id='group_1',expected_group_version=3,new_signed_limit='-0.03',quote_snapshot_hash='a'*64)
    value.update(updates);return RepriceRound.model_validate(value)


def test_credit_and_unequal_leg_ratios_are_exact_and_audited():
    spec=N(legs=[N(leg_id='long',ratio=2),N(leg_id='short',ratio=-3)])
    command=request(leg_prices=[dict(leg_id='long',price='0.03'),dict(leg_id='short',price='0.03')])
    validate_reprice_legs(spec,command)
    assert command.model_dump(mode='json')['leg_prices'][0]['price']=='0.03'
    with pytest.raises(OptionDomainError,match='REPRICE_NET_MISMATCH'):
        validate_reprice_legs(spec,request(new_signed_limit='0.03',leg_prices=command.model_dump()['leg_prices']))


@pytest.mark.parametrize('legs',[[dict(leg_id='long',price='1')],[dict(leg_id='long',price='1'),dict(leg_id='long',price='1')],[dict(leg_id='long',price='1'),dict(leg_id='wrong',price='1')]])
def test_every_fixed_leg_is_required_once(legs):
    with pytest.raises(OptionDomainError,match='REPRICE_LEGS_CHANGED'):
        validate_reprice_legs(N(legs=[N(leg_id='long',ratio=1),N(leg_id='short',ratio=-1)]),request(leg_prices=legs))


def test_legacy_net_price_request_keeps_original_wire():
    assert 'leg_prices' not in request().model_dump(mode='json')
    validate_reprice_legs(N(legs=[]),request())


def test_revision_context_only_offers_reconciled_armed_holdings():
    current=dict(resource_version=2,state='HOLDING',entry_request=dict(context=SPEC['execution_target']),preparation={'ok':True},protection=dict(session=dict(status='ARMED',resource_version=5),spec=SPEC))
    result=control_view(current)
    assert result['requests']['revise-prices']['expected_protection_version']==5
    assert result['confirmed_exit_policy']==SPEC['exit_policy']
    for changed in [dict(session=dict(status='EXIT_WORKING',resource_version=5)),dict(recovery={'status':'RECOVERING'}),dict(residual_exit={'active':True})]:
        current['protection']={**dict(session=dict(status='ARMED',resource_version=5),spec=SPEC),**changed}
        assert 'revise-prices' not in control_view(current)['requests']


def test_authenticated_revision_route_returns_durable_receipt_and_exposes_pending_state():
    from unittest.mock import AsyncMock
    from fastapi.testclient import TestClient
    from ati_shared_sdk.common.http_security import create_access_token
    from src.options_service.application import create_app
    receipt=dict(command_id='chart-revise',status='ACCEPTED',resource_id='control_1',resource_version=1,status_url='/options-api/v1/controls/control_1',correlation_id='control_1')
    service=N(control=AsyncMock(return_value=receipt),controls=N(get=AsyncMock(return_value=dict(control_id='control_1',phase='PENDING',reasons=[]))))
    app=create_app(service,jwt_secret='isolated-chart-test-secret',worker_enabled=False)
    token=create_access_token('owner',secret='isolated-chart-test-secret',expire_minutes=5,roles=['admin'])
    client=TestClient(app,headers={'Authorization':'Bearer '+token,'Idempotency-Key':'chart-revise'})
    body=dict(context=SPEC['execution_target'],expected_version=3,expected_protection_version=5,reason='User verified graph prices',
        new_stop_value=SPEC['exit_policy']['initial_stop_value'],exit_policy=SPEC['exit_policy'],price_revision=True)
    response=client.post('/options-api/v1/rounds/round_1/revise-prices',json=body)
    assert response.status_code==202 and response.json()==receipt
    args=service.control.await_args.args
    assert args[0]=='round_1' and args[2:] == ('owner','chart-revise','REVISE_PRICES')
    assert args[1].expected_protection_version==5 and args[1].price_revision
    assert client.get('/options-api/v1/controls/control_1').json()['phase']=='PENDING'
    rejected=client.post('/options-api/v1/rounds/round_1/revise-prices',json={**body,'price_revision':False})
    assert rejected.status_code==422 and service.control.await_count==1
    anonymous=TestClient(app).post('/options-api/v1/rounds/round_1/revise-prices',json=body,headers={'Idempotency-Key':'anonymous'})
    assert anonymous.status_code==401 and service.control.await_count==1
