from types import SimpleNamespace

import pytest

from src.server.middleware import DemoModeMiddleware, _call_next_allowing_client_disconnect


class _Request:
    method = "GET"
    url = SimpleNamespace(path="/api/license/cloud/account-summary")

    def __init__(self, *, disconnected: bool) -> None:
        self._disconnected = disconnected

    async def is_disconnected(self) -> bool:
        return self._disconnected


async def _no_response(_request):
    raise RuntimeError("No response returned.")


@pytest.mark.asyncio
async def test_disconnected_client_does_not_escape_as_server_error() -> None:
    response = await _call_next_allowing_client_disconnect(
        _Request(disconnected=True),
        _no_response,
    )

    assert response.status_code == 499


@pytest.mark.asyncio
async def test_no_response_error_is_not_hidden_for_connected_client() -> None:
    with pytest.raises(RuntimeError, match="No response returned"):
        await _call_next_allowing_client_disconnect(
            _Request(disconnected=False),
            _no_response,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize('demo,method,path', [
    (False, 'GET', '/api/spec/report/optimization'),
    (True, 'GET', '/api/spec/report/optimization/strategies'),
    (True, 'POST', '/auth/login'),
])
async def test_demo_middleware_handles_disconnect_in_every_pass_through_branch(monkeypatch, demo, method, path):
    monkeypatch.setenv('APP_ENV', 'demo' if demo else 'local')
    request = _Request(disconnected=True)
    request.method = method
    request.url = SimpleNamespace(path=path)
    assert (await DemoModeMiddleware(None).dispatch(request, _no_response)).status_code == 499
    request._disconnected = False
    with pytest.raises(RuntimeError, match='No response returned'):
        await DemoModeMiddleware(None).dispatch(request, _no_response)


@pytest.mark.asyncio
async def test_real_asgi_disconnect_without_response_does_not_become_500(monkeypatch):
    monkeypatch.setenv('APP_ENV', 'local')
    async def disconnected_app(scope, receive, send):
        assert (await receive())['type'] == 'http.request'
        assert (await receive())['type'] == 'http.disconnect'
        # A downstream cancellation path exits without response headers.
    messages = []
    received = False
    async def receive():
        nonlocal received
        if not received:
            received = True
            return {'type': 'http.request', 'body': b'', 'more_body': False}
        return {'type': 'http.disconnect'}
    async def send(message):
        messages.append(message)
    await DemoModeMiddleware(disconnected_app)(
        {'type': 'http', 'method': 'GET', 'path': '/api/spec/report/optimization',
         'headers': [], 'query_string': b'', 'http_version': '1.1'}, receive, send)
    assert messages[0]['status'] == 499
