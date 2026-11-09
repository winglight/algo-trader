"""The in-product API explorer remains authenticated in release images."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from ati_shared_sdk.common.http_security import create_access_token
from src.server.middleware import AuthMiddleware


def test_authenticated_aggregate_works_with_public_openapi_disabled(tmp_path, monkeypatch):
    root = Path(__file__).parents[1]
    spec = importlib.util.spec_from_file_location('docs_cleanup_test', root / 'docker/cleanup_source.py')
    cleanup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cleanup)
    staged = tmp_path / 'src/server/routes/docs.py'
    staged.parent.mkdir(parents=True)
    staged.write_text((root / 'src/server/routes/docs.py').read_text())
    cleanup.process_file(str(staged))
    spec = importlib.util.spec_from_file_location('src.server.routes.release_docs_test', staged)
    docs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(docs)
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.state.auth_optional = False
    app.state.settings = SimpleNamespace(service_docs=[], docs_request_timeout=1,
        service_docs_auth_header_name=None, service_docs_auth_header_value=None,
        app_name='ATI Trading System')
    app.add_middleware(AuthMiddleware, secret='synthetic-docs-test-secret')
    app.include_router(docs.router)
    client = TestClient(app)
    assert client.get('/system/docs/aggregate').status_code == 401
    token = create_access_token('owner', secret='synthetic-docs-test-secret', expire_minutes=5, roles=('admin',))
    response = client.get('/system/docs/aggregate', headers={'Authorization': f'Bearer {token}'})
    assert response.status_code == 200, response.text
    assert response.json()['services'][0]['openapi']['paths']['/system/docs/aggregate']
    assert client.get('/openapi.json').status_code == 404

    @app.get('/account/state', tags=['account'])
    def account_state():
        return {'state': 'test fixture'}

    async def downstream(_self, include_spec=True):
        return [docs.ServiceDocResult('account', 'http://account/openapi.json', 'error',
                                      error='HTTP Error 404', http_status=404),
                docs.ServiceDocResult('orders', 'http://orders/openapi.json', 'error',
                                      error='HTTP Error 403', http_status=403)]
    monkeypatch.setattr(docs.ServiceDocsAggregator, 'collect', downstream)
    app.openapi_schema = None
    app.state._cached_openapi_document = None
    result = client.get('/system/docs/aggregate', headers={'Authorization': f'Bearer {token}'}).json()
    account, orders = result['services'][1:]
    assert account['kind'] == 'gateway'
    assert account['status'] == 'online'
    assert account['url'] is None
    assert set(account['openapi']['paths']) == {'/account/state'}
    assert account['openapi']['x-ati-documentation-source']['service'] == 'account'
    # A genuine auth/service error must remain visible; no generic fallback.
    assert orders['status'] == 'error'
    assert orders['error'] == 'HTTP Error 403'
