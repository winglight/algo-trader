"""A retired VPS must not expose or advertise Local options execution."""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException

from src.server.routes import include_routes
from src.server.routes.options import proxy_options
from src.server.local_automation import catalog
from src.server.local_mcp_policy import ALL_SCOPES


def test_disabled_deployment_keeps_stock_routes_but_omits_option_proxy(monkeypatch):
    monkeypatch.setenv('ATI_OPTIONS_ENABLED', 'false')
    app = FastAPI()
    include_routes(app)
    paths = {route.path for route in app.routes}
    assert '/options-api/v1/{path:path}' not in paths
    assert '/healthz' in paths


def test_disabled_deployment_removes_options_from_unified_tool_discovery(monkeypatch):
    monkeypatch.setenv('ATI_OPTIONS_ENABLED', 'false')
    names = {item['name'] for item in catalog(ALL_SCOPES)}
    assert 'local_runtime_status' in names
    assert not any(name.startswith('local_options_') for name in names)


def test_direct_dispatch_cannot_bypass_the_disabled_proxy(monkeypatch):
    import asyncio
    monkeypatch.setenv('ATI_OPTIONS_ENABLED', 'false')
    with pytest.raises(HTTPException) as caught:
        asyncio.run(proxy_options('mcp', SimpleNamespace(), SimpleNamespace()))
    assert caught.value.status_code == 410


def test_local_deployment_keeps_options_routes_by_default(monkeypatch):
    monkeypatch.delenv('ATI_OPTIONS_ENABLED', raising=False)
    app = FastAPI()
    include_routes(app)
    assert '/options-api/v1/{path:path}' in {route.path for route in app.routes}
