from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from fastapi.testclient import TestClient
from src.broker_runner.application import create_app

PAYLOAD={'contract':{'symbol':'MNQ','secType':'FUT'},'instrument_id':'conid:1','side':'SELL','position_effect':'OPEN'}

@pytest.mark.parametrize('failure,code', [(ValueError('quote is stale'),'execution_preparation_invalid'),
                                        (TimeoutError(),'execution_quote_unavailable')])
def test_preparation_preserves_actionable_failure_without_calling_a_writer(monkeypatch,failure,code):
    prepare=AsyncMock(side_effect=failure)
    monkeypatch.setattr('src.broker_runner.execution_policy.prepare_strategy_execution',prepare)
    app=create_app()
    with TestClient(app) as client:
        app.state.broker_account_profile_service=SimpleNamespace(repository=object())
        response=client.post('/broker/execution/prepare',json=PAYLOAD)
        assert response.status_code==400
        assert response.json()['code']==code
        assert 'Internal Server' not in response.text
    prepare.assert_awaited_once()

@pytest.mark.parametrize('identity', ['account_id','profile_id','adapter_id','environment'])
def test_preparation_business_contract_does_not_accept_execution_selection(identity):
    with TestClient(create_app()) as client:
        response=client.post('/broker/execution/prepare',json={**PAYLOAD,identity:'override'})
    assert response.status_code==422
