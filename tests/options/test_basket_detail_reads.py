"""The default detail read must never wait for optional live binding metadata."""
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from ati_shared_sdk.common.http_security import create_access_token
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.application import create_app


def fixture():
    retained={'basket_id':'owned','resource_version':7,'projection_revision':42,
        'execution_target':{'account_id':'retained'},'plan':{'plan_id':'saved'}}
    service=N(repository=N(read=AsyncMock(return_value=retained)),
        read=AsyncMock(side_effect=RuntimeError('Optional Runner lookup must not run')))
    app=create_app(service,jwt_secret='detail-read-regression',worker_enabled=False)
    token=create_access_token('alice',secret='detail-read-regression',expire_minutes=5)
    return TestClient(app,headers={'Authorization':'Bearer '+token}),service,retained


def test_detail_returns_owned_saved_facts_without_runner_or_limits():
    client,service,retained=fixture()
    response=client.get('/options-api/v1/baskets/owned')
    assert response.status_code==200
    value=response.json()
    assert all(value[key]==expected for key,expected in retained.items())
    assert value['binding_observation']=='NOT_REQUESTED'
    assert value['current_binding_observed'] is False
    assert value['analysis_execution_target'] is None
    assert value['execution_context_changed'] is None
    service.read.assert_not_awaited()
    service.repository.read.assert_awaited_once_with('owned','alice')
    assert 'options_app;dur=' in response.headers['server-timing']


def test_live_binding_observation_remains_explicit_and_owner_scoped():
    client,service,_=fixture()
    service.read.side_effect=None;service.read.return_value={'analysis_execution_target':{'account_id':'current'}}
    assert client.get('/options-api/v1/baskets/owned?observe_binding=true').json()==service.read.return_value
    service.read.assert_awaited_once_with('owned','alice')
    service.repository.read.assert_not_awaited()


def test_default_read_preserves_authentication_and_owner_rejections():
    client,service,_=fixture()
    assert client.get('/options-api/v1/baskets/owned',headers={'Authorization':''}).status_code==401
    service.repository.read.assert_not_awaited()
    service.repository.read.side_effect=OptionDomainError('BASKET_NOT_FOUND','Not owned',status=404)
    assert client.get('/options-api/v1/baskets/other').status_code==404
    service.read.assert_not_awaited()
