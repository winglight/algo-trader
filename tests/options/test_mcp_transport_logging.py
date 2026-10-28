"""Transport diagnostics are fixed metadata, never OAuth or account payloads."""
import logging
from types import SimpleNamespace

from fastapi.testclient import TestClient
from ati_shared_sdk.common.http_security import create_access_token
from src.options_service.application import create_app


def test_mcp_transport_records_status_without_secrets(caplog):
    app = create_app(SimpleNamespace(), jwt_secret='synthetic-secret', worker_enabled=False)
    token = create_access_token('synthetic-owner', secret='synthetic-secret', expire_minutes=5, roles=['admin'])
    client = TestClient(app)
    with caplog.at_level(logging.INFO, logger='src.options_service.application'):
        response = client.post('/options-api/v1/mcp?state=hidden-state&code=hidden-code',
            headers={'Authorization': 'Bearer '+token, 'Cookie': 'hidden-cookie', 'X-Request-ID': 'hidden-client-id'},
            json={'jsonrpc': '2.0', 'id': 'hidden-rpc-id', 'method': 'initialize',
                  'params': {'protocolVersion': '2025-03-26', 'clientInfo': {'name': 'hidden-name', 'version': 'hidden-version'}}})
        assert response.status_code == 200
        response = client.post('/options-api/v1/mcp', json={'jsonrpc': '2.0', 'id': 'hidden-unauth-id', 'method': 'tools/list'})
        assert response.status_code == 401
    records = [r for r in caplog.records if r.name == 'src.options_service.application']
    assert len(records) == 2
    assert [r.http_status for r in records] == [200, 401]
    for record in records:
        assert record.path == '/options-api/v1/mcp'
        assert len(record.request_id) == 32
        serialized = repr(record.__dict__)
        for secret in (token, 'hidden-', 'synthetic-owner', 'synthetic-secret', 'Authorization', 'Cookie'):
            assert secret not in serialized
        assert 'http_method=POST' in record.getMessage()
