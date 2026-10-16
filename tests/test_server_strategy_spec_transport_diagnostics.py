"""Exercise the actual proxy function with external dependencies replaced."""
import ast
import asyncio
import logging
from pathlib import Path
import re
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException, Response


@pytest.fixture
def proxy():
    source = (Path(__file__).resolve().parents[1] / 'src/server/routes/strategy_spec.py').read_text()
    tree = ast.parse(source)
    names = {'_proxy_request', '_transport_failure_path', '_strategy_spec_upstream_path', '_filter_headers', '_requires_local_admin'}
    nodes = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names]
    ns = {'httpx': httpx, 're': re, 'LOGGER': logging.getLogger('proxy.diagnostic.test'),
          'HTTPException': HTTPException, 'Response': Response, 'status': SimpleNamespace(HTTP_503_SERVICE_UNAVAILABLE=503),
          '_GET_CACHE': {}, 'require_service_license': lambda *a, **k: None,
          'cloud_context_headers_from_request': lambda request: {},
          '_request_timeout': lambda request, path, timeout, payload: timeout}
    clock = iter([10.0, 10.125])
    ns['time_module'] = SimpleNamespace(monotonic=lambda: next(clock))
    async def resolve(request):
        return 'http://strategy-spec-service:8114', 10.0, None
    ns['_resolve_service_url'] = resolve
    module = ast.Module(body=[ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0), *nodes], type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), 'strategy_spec.py', 'exec'), ns)
    return ns


@pytest.mark.parametrize('exc_type', [httpx.ReadTimeout, httpx.ConnectError])
def test_failure_diagnostics_preserve_503_and_avoid_sensitive_data(proxy, monkeypatch, caplog, exc_type):
    calls = []
    class Client:
        def __init__(self, **kw):
            calls.append(kw)
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def request(self, *args, **kw):
            raise exc_type('')
    monkeypatch.setattr(httpx, 'AsyncClient', Client)
    async def body():
        return b'private-body'
    request = SimpleNamespace(method='GET', state=SimpleNamespace(request_id='req-123'),
        headers={'Authorization': 'Bearer private-token'}, query_params={'secret':'private-query'}, body=body)
    with caplog.at_level(logging.WARNING), pytest.raises(HTTPException) as error:
        asyncio.run(proxy['_proxy_request'](request, 'deployments/44/risk-ee/summary', SimpleNamespace(roles=[])))
    assert error.value.status_code == 503
    assert len(calls) == 1
    assert calls[0]['timeout'] == 10.0
    record = caplog.records[-1]
    assert record.exception_type == exc_type.__name__
    assert record.upstream_route == '/spec/deployments/{deployment_id}/risk-ee/summary'
    assert record.elapsed_ms == 125.0
    assert record.timeout_seconds == 10.0
    assert record.upstream_request_id == 'req-123'
    assert 'private-' not in repr(record.__dict__)


@pytest.mark.parametrize('path, expected', [
    ('/spec/deployments', '/spec/deployments'),
    ('/spec/deployments/43', '/spec/deployments/{deployment_id}'),
    ('/spec/deployments/44/detail', '/spec/deployments/{deployment_id}/detail'),
    ('/spec/deployments/44/runtime-log-groups', '/spec/deployments/{deployment_id}/runtime-log-groups'),
    ('/spec/deployments/user-secret/risk-ee/summary', 'other'),
    ('/spec/deployments/44/risk-ee/summary?token=secret', 'other'),
    ('/spec/private-secret', 'other'),
])
def test_only_allowlisted_route_shapes_are_logged(proxy, path, expected):
    assert proxy['_transport_failure_path'](path) == expected


def test_unsafe_request_id_and_exception_message_are_not_logged(proxy, monkeypatch, caplog):
    class Client:
        def __init__(self, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def request(self, *args, **kw): raise httpx.ReadTimeout('private-exception-url')
    monkeypatch.setattr(httpx, 'AsyncClient', Client)
    async def body(): return b''
    request = SimpleNamespace(method='GET', state=SimpleNamespace(request_id='bad\nprivate-id'), headers={}, query_params={}, body=body)
    with caplog.at_level(logging.WARNING), pytest.raises(HTTPException):
        asyncio.run(proxy['_proxy_request'](request, 'private-secret', SimpleNamespace(roles=[])))
    record = caplog.records[-1]
    assert record.upstream_request_id is None
    assert record.upstream_route == 'other'
    assert 'private-' not in repr(record.__dict__)


def test_success_response_is_unchanged_and_has_no_warning(proxy, monkeypatch, caplog):
    class Client:
        def __init__(self, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def request(self, *args, **kw):
            return httpx.Response(200, json={'ok': True})
    monkeypatch.setattr(httpx, 'AsyncClient', Client)
    async def body(): return b''
    request = SimpleNamespace(method='GET', state=SimpleNamespace(), headers={}, query_params={}, body=body)
    with caplog.at_level(logging.WARNING):
        result = asyncio.run(proxy['_proxy_request'](request, 'deployments/44/risk-ee/summary', SimpleNamespace(roles=[])))
    assert result.status_code == 200
    assert result.body == b'{"ok":true}'
    assert not caplog.records


def test_correlation_field_survives_standard_request_id_filter(proxy, monkeypatch, caplog):
    from ati_shared_sdk.app_logging.context import RequestIdFilter
    class Client:
        def __init__(self, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def request(self, *args, **kw): raise httpx.ReadTimeout('')
    monkeypatch.setattr(httpx, 'AsyncClient', Client)
    async def body(): return b''
    request = SimpleNamespace(method='GET', state=SimpleNamespace(request_id='safe-123'), headers={}, query_params={}, body=body)
    with caplog.at_level(logging.WARNING), pytest.raises(HTTPException):
        asyncio.run(proxy['_proxy_request'](request, 'deployments/44', SimpleNamespace(roles=[])))
    record = caplog.records[-1]
    assert RequestIdFilter().filter(record)
    assert record.upstream_request_id == 'safe-123'


@pytest.mark.parametrize('request_id', ['', 'a' * 64, 'a' * 65, 'id\r\nsecret', None, 123])
def test_boundary_ids_through_logging_pipeline(proxy, monkeypatch, caplog, request_id):
    import json
    from ati_shared_sdk.app_logging.context import RequestIdFilter, bind_request_id
    from ati_shared_sdk.app_logging.setup import JSONFormatter

    calls = []

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def request(self, *args, **kwargs):
            calls.append(1)
            raise httpx.ConnectTimeout('private-error')

    monkeypatch.setattr(httpx, 'AsyncClient', Client)

    async def body():
        return b'secret-body'

    request = SimpleNamespace(
        method='GET', state=SimpleNamespace(request_id=request_id),
        headers={}, query_params={}, body=body,
    )
    with caplog.at_level(logging.WARNING), pytest.raises(HTTPException) as error:
        asyncio.run(proxy['_proxy_request'](
            request, 'deployments/123/detail', SimpleNamespace(roles=[]),
        ))
    assert error.value.status_code == 503
    assert error.value.detail == 'private-error'
    assert calls == [1]
    record = caplog.records[-1]
    with bind_request_id('normal-global-id'):
        RequestIdFilter().filter(record)
    output = json.loads(JSONFormatter().format(record))
    expected_id = request_id if isinstance(request_id, str) and len(request_id) == 64 else None
    assert output['upstream_request_id'] == expected_id
    assert output['upstream_route'] == '/spec/deployments/{deployment_id}/detail'
    assert output['exception_type'] == 'ConnectTimeout'
    assert output['elapsed_ms'] == 125.0
    assert 'private-error' not in json.dumps(output)
    assert 'secret-body' not in json.dumps(output)
