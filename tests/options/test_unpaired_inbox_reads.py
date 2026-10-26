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


def test_fresh_account_limits_are_explicitly_unknown_without_activation(unpaired_client):
    client, service = unpaired_client
    target = ExecutionTarget(broker='IBKR', environment='PAPER', account_id='isolated', profile_id='ibkr_paper', expected_generation=1)
    service.guard = SimpleNamespace(current=AsyncMock(return_value=target), guard=AsyncMock())
    service.risk = SimpleNamespace(account_limits=AsyncMock(side_effect=OptionDomainError('ACCOUNT_ADMISSION_UNAVAILABLE', 'No budget')))
    response = client.get('/options-api/v1/accounts/current/limits')
    assert response.status_code == 200
    value = response.json()
    assert value == {'available': False, 'reason_code': 'ACCOUNT_ADMISSION_UNAVAILABLE', 'context': target.model_dump(mode='json'), 'can_edit': False}
    assert service.guard.guard.await_count == 2
    service.risk.account_limits.side_effect = OptionDomainError('EXECUTION_TARGET_CHANGED', 'Connection changed', status=409)
    changed = client.get('/options-api/v1/accounts/current/limits')
    assert changed.status_code == 200
    assert changed.json() == {**value, 'reason_code': 'EXECUTION_TARGET_CHANGED'}
    # An actual connection switch during a read still rejects; no stale
    # budget or unavailable display may mask a changed execution identity.
    service.guard.current.side_effect = [target, target.model_copy(update={'expected_generation': 2})]
    assert client.get('/options-api/v1/accounts/current/limits').status_code == 409


@pytest.mark.parametrize('path', ['/imports', '/imports/owned/review', '/imports/owned/accept'])
def test_unpaired_receive_review_and_accept_still_require_trust(unpaired_client, path):
    client, service = unpaired_client
    response = client.post('/options-api/v1' + path, json={}, headers={'Idempotency-Key': 'no-untrusted-import'})
    assert response.status_code >= 400
    assert response.json()['error']['code'] == 'LOCAL_IMPORTS_UNAVAILABLE'
    assert service.imports is None
