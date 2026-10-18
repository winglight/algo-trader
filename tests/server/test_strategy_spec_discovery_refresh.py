"""Service address refresh regression; HTTP and licensing are isolated test doubles."""
from functools import partial
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from src.server.application import _merge_settings_with_discovery
from src.server.config import AppSettings
from src.server.discovery import ServiceInstance
from src.server.routes import strategy_spec as proxy


def refreshed(settings, url):
    return _merge_settings_with_discovery(
        settings, {"strategy-spec": ServiceInstance(name="strategy-spec", url=url)}
    )


def test_refresh_replaces_old_address_without_changing_timeouts(monkeypatch):
    monkeypatch.delenv("STRATEGY_SPEC_SERVICE_URL", raising=False)
    original = AppSettings(strategy_spec_service_url="http://old.test:8114",
                           strategy_spec_request_timeout=7.5,
                           strategy_spec_long_request_timeout=42)
    updated = refreshed(original, "http://new.test:8115")
    assert updated.strategy_spec_service_url == "http://new.test:8115"
    assert updated.strategy_spec_request_timeout == 7.5
    assert updated.strategy_spec_long_request_timeout == 42
    assert original.strategy_spec_service_url == "http://old.test:8114"
    assert refreshed(updated, "http://third.test:8116").strategy_spec_service_url == "http://third.test:8116"


@pytest.mark.parametrize("discovered", [{}, {"strategy-spec": None}])
def test_missing_discovery_preserves_existing_fallback(monkeypatch, discovered):
    monkeypatch.delenv("STRATEGY_SPEC_SERVICE_URL", raising=False)
    settings = AppSettings(strategy_spec_service_url="http://configured.test:8114")
    assert _merge_settings_with_discovery(settings, discovered).strategy_spec_service_url == settings.strategy_spec_service_url


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["/spec", "/specs", "/api/spec", "/api/specs"])
@pytest.mark.parametrize("method,path", [("POST", "deployments/42/stop"), ("GET", "deployments/44/risk-ee/summary")])
async def test_proxy_uses_rotated_address_once(monkeypatch, prefix, method, path):
    app = FastAPI()
    app.include_router(proxy.router)
    app.include_router(proxy.compat_router)
    app.state.settings = AppSettings(strategy_spec_service_url="http://old.test:8114")
    app.dependency_overrides[proxy.get_current_user] = lambda: SimpleNamespace(roles=["admin"])
    monkeypatch.setattr(proxy, "require_service_license", lambda *a, **kw: None)
    monkeypatch.setattr(proxy, "cloud_context_headers_from_request", lambda request: {})
    calls = []

    def upstream(request):
        calls.append(request)
        if request.url.host == "old.test":
            raise httpx.ConnectError("old service unavailable", request=request)
        return httpx.Response(200, json={"ok": True})

    real_client = httpx.AsyncClient
    async with real_client(transport=httpx.ASGITransport(app=app), base_url="http://gateway.test") as client:
        monkeypatch.setattr(proxy.httpx, "AsyncClient", partial(real_client, transport=httpx.MockTransport(upstream)))
        before = await client.request(method, prefix + "/" + path, content=b'{"test":true}')
        assert before.status_code == 503
        assert len(calls) == 1
        app.state.settings = refreshed(app.state.settings, "http://new.test:8115")
        after = await client.request(method, prefix + "/" + path, content=b'{"test":true}')
        assert after.status_code == 200
        assert after.json() == {"ok": True}
        assert len(calls) == 2
        assert calls[-1].url.host == "new.test"
        assert calls[-1].url.port == 8115
        assert calls[-1].url.path == "/spec/" + path
        assert calls[-1].method == method
        assert calls[-1].content == b'{"test":true}'
        assert calls[-1].extensions["timeout"]["read"] == 10.0
