import asyncio
import importlib.util
from pathlib import Path
import pytest

spec = importlib.util.spec_from_file_location('timing', Path(__file__).parents[1] / 'src/server/request_timing.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

async def receive():
    return {'type': 'http.request', 'body': b''}

async def invoke(app, path='/account/watchlist', method='GET'):
    messages = []
    async def send(msg):
        messages.append(msg)
    scope = {'type': 'http', 'path': path, 'method': method, 'query_string': b'token=secret', 'headers': [(b'authorization', b'secret')]}
    await app(scope, receive, send)
    return messages

@pytest.mark.asyncio
async def test_preserves_body_and_header_without_private_data(caplog):
    original = {'type': 'http.response.start', 'status': 200, 'headers': [(b'server-timing', b'upstream;dur=1')]}
    async def endpoint(scope, receive, send):
        with m.discovery_timing():
            await asyncio.sleep(.001)
        await send(original)
        await send({'type': 'http.response.body', 'body': b'secret body'})
    caplog.set_level('INFO')
    messages = await invoke(m.ChartRequestTiming(m.ChartApplicationTiming(endpoint)))
    assert original['headers'] == [(b'server-timing', b'upstream;dur=1')]
    header = messages[0]['headers'][-1][1]
    assert b'gateway;dur=' in header and b'application;dur=' in header
    assert messages[1]['body'] == b'secret body'
    assert 'secret' not in caplog.text and 'authorization' not in caplog.text
    assert 'discovery_calls=1' in caplog.text
    assert m._current.get() is None

@pytest.mark.asyncio
async def test_auth_rejection_has_no_application_span():
    async def reject(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 401, 'headers': []})
    result = await invoke(m.ChartRequestTiming(reject))
    assert b'application;' not in result[0]['headers'][-1][1]
    assert result[0]['status'] == 401

@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [ValueError, asyncio.CancelledError])
async def test_failure_propagates_without_exception_contents(caplog, failure):
    async def fail(scope, receive, send):
        with m.discovery_timing():
            raise failure('sensitive error')
    caplog.set_level('INFO')
    with pytest.raises(failure):
        await invoke(m.ChartRequestTiming(m.ChartApplicationTiming(fail)))
    assert 'sensitive' not in caplog.text
    assert m._current.get() is None

@pytest.mark.asyncio
async def test_parallel_requests_are_isolated(caplog):
    async def endpoint(scope, receive, send):
        with m.discovery_timing():
            await asyncio.sleep(.001)
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
    caplog.set_level('INFO')
    app = m.ChartRequestTiming(m.ChartApplicationTiming(endpoint))
    await asyncio.gather(*(invoke(app) for _ in range(12)))
    assert len(caplog.records) == 12
    assert all('discovery_calls=1' in r.message for r in caplog.records)

@pytest.mark.asyncio
@pytest.mark.parametrize('path,method', [('/account/private123','GET'), ('/account/watchlist','POST'), ('/auth/login','GET')])
async def test_unrelated_requests_untouched(caplog, path, method):
    async def endpoint(scope, receive, send):
        assert m._current.get() is None
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
    caplog.set_level('INFO')
    messages = await invoke(m.ChartRequestTiming(m.ChartApplicationTiming(endpoint)), path, method)
    assert messages[0]['headers'] == [] and not caplog.records
