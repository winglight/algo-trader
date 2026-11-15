"""Exercise the gateway's actual resolver callback with the shared SDK.

Extract only the callback to isolate app startup (Docker/Redis/other services).
No authentication, service-health or request handling is replaced by this test.
"""
import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
import importlib.util
_spec = importlib.util.spec_from_file_location("request_timing", Path(__file__).parents[1] / "src/server/request_timing.py")
_timing = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_timing)

from ati_shared_sdk.common.discovery import ServiceInstance
from ati_shared_sdk.shared.service_config import ServiceConfigResolver


def callback(discovery):
    path = Path(__file__).parents[1] / 'src/server/application.py'
    tree = ast.parse(path.read_text())
    body = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)
                and n.name == '_resolve_discovered_service_url')
    env = dict(discovery_timing=_timing.discovery_timing, ServiceConfigResolver=ServiceConfigResolver,
               resources=SimpleNamespace(service_discovery=discovery),
               settings=SimpleNamespace(service_discovery_enabled=True),
               runtime_service_resolvers={})
    exec(compile(ast.Module(body=[body], type_ignores=[]), str(path), 'exec'), env)
    return env, env[body.name]


class Discovery:
    def __init__(self, url='http://service:8000', delay=0):
        self.url, self.delay, self.calls = url, delay, []

    async def get_service(self, name):
        self.calls.append(name)
        await asyncio.sleep(self.delay)
        return ServiceInstance(name, self.url) if self.url else None


@pytest.mark.asyncio
async def test_serial_market_requests_do_not_repeat_discovery():
    discovery = Discovery(delay=.025)
    _, resolve = callback(discovery)
    # MarketDataServiceClient serializes its refresh callback under a lock.
    for _ in range(20):
        assert await resolve('market-data') == 'http://service:8000'
    assert discovery.calls == ['market-data']


@pytest.mark.asyncio
async def test_concurrent_cold_readers_share_one_complete_result():
    discovery = Discovery(delay=.025)
    _, resolve = callback(discovery)
    results = await asyncio.gather(*(resolve('account') for _ in range(20)))
    assert results == ['http://service:8000'] * 20
    assert discovery.calls == ['account']


@pytest.mark.asyncio
async def test_service_identity_and_discovery_replacement_are_not_shared():
    original = Discovery()
    env, resolve = callback(original)
    await resolve('account')
    await resolve('market-data')
    assert original.calls == ['account', 'market-data']
    replacement = Discovery('http://replacement:8000')
    env['resources'].service_discovery = replacement
    assert await resolve('account') == 'http://replacement:8000'
    assert replacement.calls == ['account']


@pytest.mark.asyncio
async def test_sdk_refresh_can_observe_new_endpoint():
    discovery = Discovery()
    env, resolve = callback(discovery)
    await resolve('account')
    discovery.url = 'http://new:8000'
    env['runtime_service_resolvers']['account'][1].endpoint._last_refresh = 0
    assert await resolve('account') == 'http://new:8000'
    assert discovery.calls == ['account', 'account']


@pytest.mark.asyncio
async def test_disabled_or_absent_discovery_never_returns_cached_endpoint():
    discovery = Discovery()
    env, resolve = callback(discovery)
    await resolve('account')
    env['settings'].service_discovery_enabled = False
    assert await resolve('account') is None
    env['settings'].service_discovery_enabled = True
    env['resources'].service_discovery = None
    assert await resolve('account') is None
    assert discovery.calls == ['account']


@pytest.mark.asyncio
async def test_empty_registration_keeps_sdk_bounded_negative_cache():
    discovery = Discovery(url=None)
    env, resolve = callback(discovery)
    assert await resolve('account') is None
    assert await resolve('account') is None
    initial = len(discovery.calls)
    assert initial <= 2  # SDK may try callback then its discovery fallback.
    env['runtime_service_resolvers']['account'][1].endpoint._last_refresh = 0
    discovery.url = 'http://recovered:8000'
    assert await resolve('account') == 'http://recovered:8000'


def test_cache_is_owned_by_app_not_recreated_when_clients_rebind():
    tree = ast.parse((Path(__file__).parents[1] / 'src/server/application.py').read_text())
    owner = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                 and any(isinstance(c, ast.FunctionDef) and c.name == '_ensure_runtime_dependencies'
                         for c in n.body))
    cache = next(i for i, n in enumerate(owner.body) if isinstance(n, ast.AnnAssign)
                 and isinstance(n.target, ast.Name) and n.target.id == 'runtime_service_resolvers')
    rebind = next(i for i, n in enumerate(owner.body)
                  if isinstance(n, ast.FunctionDef) and n.name == '_ensure_runtime_dependencies')
    assert cache < rebind

@pytest.mark.asyncio
async def test_actual_callback_records_request_discovery_span(caplog):
    discovery = Discovery(delay=.005)
    _, resolve = callback(discovery)
    async def endpoint(scope, receive, send):
        await resolve('market-data')
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
    caplog.set_level('INFO')
    messages = []
    async def send(message):
        messages.append(message)
    async def receive():
        return {'type': 'http.request', 'body': b''}
    await _timing.ChartRequestTiming(_timing.ChartApplicationTiming(endpoint))(
        {'type': 'http', 'method': 'GET', 'path': '/account/watchlist'}, receive, send)
    assert 'discovery_calls=1' in caplog.text
    import re
    match = re.search(rb'discovery;dur=([0-9.]+)', messages[0]['headers'][-1][1])
    assert match and float(match[1]) >= 5
