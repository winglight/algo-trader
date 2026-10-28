"""A fresh Local install can read its inbox without enabling signed reception."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
import pytest

from ati_shared_sdk.common.http_security import create_access_token
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.options_service.application import create_app
from src.options_service.imports import LocalImportService


@pytest.fixture
def unpaired_client():
    service = SimpleNamespace(imports=None, research=None, repository=SimpleNamespace(sessions=object()))
    app = create_app(service, jwt_secret='inbox-read-regression', worker_enabled=False)
    token = create_access_token('alice', secret='inbox-read-regression', expire_minutes=5)
    return TestClient(app, headers={'Authorization': 'Bearer ' + token}), service


def test_unpaired_inbox_lists_retained_data_with_authenticated_owner(unpaired_client, monkeypatch):
    client, service = unpaired_client
    listing = AsyncMock(return_value={'items': [], 'next_cursor': None, 'projection_revision': 0})
    monkeypatch.setattr(LocalImportService, 'list', listing)
    response = client.get('/options-api/v1/imports?limit=20&status=RECEIVED')
    assert response.status_code == 200
    assert response.json()['items'] == []
    assert listing.await_args.args == ('alice',)
    query = listing.await_args.kwargs['query']
    assert query.limit == 20 and query.status == 'RECEIVED'
    assert query.include_archived is False
    assert service.imports is None
    assert client.get('/options-api/v1/imports', headers={'Authorization': ''}).status_code == 401
    assert listing.await_count == 1


def test_inbox_archive_opt_in_and_ten_item_default(unpaired_client, monkeypatch):
    client, _ = unpaired_client
    listing=AsyncMock(return_value={'items':[], 'next_cursor':None})
    monkeypatch.setattr(LocalImportService, 'list', listing)
    assert client.get('/options-api/v1/imports?include_archived=true').status_code==200
    query=listing.await_args.kwargs['query']
    assert query.include_archived is True and query.limit==10


@pytest.mark.parametrize('path,method', [('/imports/owned', 'get'), ('/import-conflicts/owned', 'conflict')])
def test_unpaired_retained_details_keep_owner_scope(unpaired_client, monkeypatch, path, method):
    client, _ = unpaired_client
    read = AsyncMock(return_value={'import_id': 'owned'})
    monkeypatch.setattr(LocalImportService, method, read)
    assert client.get('/options-api/v1' + path).status_code == 200
    read.assert_awaited_once_with('owned', 'alice')


def test_unpaired_inbox_export_is_read_only_and_owner_scoped(unpaired_client, monkeypatch):
    client, _ = unpaired_client
    export = AsyncMock(return_value=('import_id,status\n', {'Content-Disposition': 'attachment; filename="imports.csv"'}))
    monkeypatch.setattr('src.options_service.application.export_list', export)
    response = client.get('/options-api/v1/imports/export')
    assert response.status_code == 200 and response.text.endswith('import_id,status\n')
    assert export.await_args.args[1] == 'alice'
    assert export.await_args.args[3] == 'imports'


def test_optional_research_reports_pairing_readiness_without_enabling_upload(unpaired_client):
    client, service = unpaired_client
    response = client.get('/options-api/v1/consent')
    assert response.status_code == 200
    assert response.json() == {'available': False, 'pairing': {'connection_status': 'UNCONFIGURED'}}
    assert service.research is None
    assert client.get('/options-api/v1/consent', headers={'Authorization': ''}).status_code == 401
    response = client.post('/options-api/v1/consent', json={}, headers={'Idempotency-Key': 'no-upload'})
    assert response.json()['error']['code'] == 'EXCHANGE_UNCONFIGURED'


def test_fresh_account_limits_are_editable_settings_without_activation(unpaired_client):
    from ati_shared_sdk.common.options.account_limits import AccountLimitsView
    client, service = unpaired_client
    target = ExecutionTarget(broker='IBKR', environment='PAPER', account_id='isolated', profile_id='ibkr_paper', expected_generation=34)
    service.guard = SimpleNamespace(current=AsyncMock(return_value=target), guard=AsyncMock())
    value = AccountLimitsView(context=target, resource_version=0, configured=False,
        max_open_risk_cash=None, bp_limit_cash=None, server_max_open_risk_cash=None, server_bp_limit_cash=None,
        open_risk_cash=None, claimed_risk_cash=None, claimed_bp_cash=None, updated_by=None, updated_at=None,
        as_of='2026-10-28T11:00:00Z', budget_available=False)
    service.risk = SimpleNamespace(account_limits=AsyncMock(return_value=value), update_account_limits=AsyncMock(return_value=value))
    admin = create_access_token('alice', secret='inbox-read-regression', expire_minutes=5, roles=['admin'])
    response = client.get('/options-api/v1/accounts/current/limits', headers={'Authorization':'Bearer '+admin})
    assert response.status_code == 200
    assert response.json()['can_edit'] is True
    assert response.json()['max_open_risk_cash'] is None
    assert response.json()['budget_available'] is False
    assert service.risk.update_account_limits.await_count == 0
    assert client.get('/options-api/v1/accounts/current/limits').json()['can_edit'] is False
    # Same account, prior connection: settings may be saved independently.
    prior = target.model_copy(update={'expected_generation': 2})
    body = dict(context=prior.model_dump(mode='json'), expected_version=0, max_open_risk_cash='100', bp_limit_cash='200')
    headers = {'Authorization':'Bearer '+admin,'Idempotency-Key':'settings'}
    old_receipt = value.model_copy(update=dict(context=prior, configured=True, resource_version=1,
        max_open_risk_cash='100', bp_limit_cash='200', budget_available=True,
        open_risk_cash='11', claimed_risk_cash='12', claimed_bp_cash='13'))
    service.risk.update_account_limits.return_value = old_receipt
    response = client.post('/options-api/v1/accounts/current/limits',json=body,headers=headers)
    assert response.status_code == 200
    assert response.json()['context'] == target.model_dump(mode='json')
    assert response.json()['budget_available'] is False
    assert all(response.json()[field] is None for field in ('open_risk_cash','claimed_risk_cash','claimed_bp_cash'))
    assert response.json()['max_open_risk_cash'] == '100'
    assert service.risk.update_account_limits.await_args.args[0].context == prior
    assert service.risk.update_account_limits.await_args.args[0].actor == 'alice'
    # Invalid values never reach Risk, and no server policy ceiling is added.
    for amount in ('-1', 'NaN', 'Infinity', '0.0000000000001'):
        invalid = client.post('/options-api/v1/accounts/current/limits', json={**body, 'max_open_risk_cash': amount}, headers=headers)
        assert invalid.status_code >= 400
    assert service.risk.update_account_limits.await_count == 1
    # A viewer remains read only, and a previous account's modal cannot write.
    assert client.post('/options-api/v1/accounts/current/limits',json=body,headers={'Idempotency-Key':'viewer'}).status_code == 403
    other = target.model_copy(update={'account_id':'another-account'})
    service.guard.current.return_value = other
    assert client.post('/options-api/v1/accounts/current/limits',json=body,headers=headers).status_code == 409
    assert service.risk.update_account_limits.await_count == 1
    # A switch in the pre-save verification window must not reach Risk.
    service.guard.current.side_effect = [target,other]
    assert client.post('/options-api/v1/accounts/current/limits',json=body,headers=headers).status_code == 409
    assert service.risk.update_account_limits.await_count == 1
    service.guard.current.side_effect = [target,other]
    assert client.get('/options-api/v1/accounts/current/limits',headers=headers).status_code == 409
    service.guard.current.side_effect = None
    service.guard.current.return_value = target
    # Identical browser retry after another reconnect preserves its permanent
    # command identity while projecting only the current display context.
    first_command = service.risk.update_account_limits.await_args.args[0]
    next_target = target.model_copy(update={'expected_generation':35})
    service.guard.current.return_value = next_target
    retried = client.post('/options-api/v1/accounts/current/limits',json=body,headers=headers)
    assert retried.status_code == 200
    assert service.risk.update_account_limits.await_args.args[0] == first_command
    assert retried.json()['context'] == next_target.model_dump(mode='json')
    assert retried.json()['resource_version'] == 1
    assert retried.json()['budget_available'] is False
    service.risk.update_account_limits.side_effect = OptionDomainError('VERSION_CONFLICT','changed',status=409)
    assert client.post('/options-api/v1/accounts/current/limits',json=body,headers=headers).status_code == 409


@pytest.mark.parametrize('path', ['/imports', '/imports/owned/review', '/imports/owned/accept'])
def test_unpaired_receive_review_and_accept_still_require_trust(unpaired_client, path):
    client, service = unpaired_client
    response = client.post('/options-api/v1' + path, json={}, headers={'Idempotency-Key': 'no-untrusted-import'})
    assert response.status_code >= 400
    assert response.json()['error']['code'] == 'LOCAL_IMPORTS_UNAVAILABLE'
    assert service.imports is None

