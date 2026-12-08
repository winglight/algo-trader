"""Synthetic OAuth -> real Gateway -> real Options MCP; no external transport."""

# ruff: noqa: F811 -- imported pytest fixtures are intentionally parameter names.
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
from jsonschema import Draft202012Validator
import pytest

from ati_shared_sdk.common.options.local_mcp import TOOLS
from ati_options.application import create_app as options_app
from tests.test_local_mcp_oauth import app as base_app, client, access, MCP_PATH, SCOPES
from starlette.middleware import Middleware
from ati_shared_sdk.common.audit_middleware import AuditHTTPMiddleware
from src.server.middleware import (
    RequestIdMiddleware,
    DemoModeMiddleware,
)


@pytest.fixture
def app(base_app):
    # Same ordering as application.create_app, retaining real OAuth/Auth/CORS.
    # Audit reporter is a local spy; no collector or external network exists.
    base_app.state.audit_fixture = Mock(enabled=True)
    base_app.user_middleware.extend(
        [
            Middleware(AuditHTTPMiddleware, service="api", reporter=base_app.state.audit_fixture),
            Middleware(DemoModeMiddleware),
            Middleware(RequestIdMiddleware),
        ]
    )
    return base_app


@pytest.fixture
def actual_options(app,monkeypatch):
    from tests.product_fixture import authorize_products
    from ati_shared_sdk.common.product_access import ProductAccess
    authorize_products(app.state.license_manager,monkeypatch)
    service = SimpleNamespace(
        guard=SimpleNamespace(current=AsyncMock(), guard=AsyncMock()),
        start=AsyncMock(),
        read=AsyncMock(),
    )
    upstream = options_app(service, jwt_secret=app.state.settings.jwt_secret, worker_enabled=False,product_access=ProductAccess(app.state.license_manager.snapshot))
    app.state.options_service_transport = httpx.ASGITransport(app=upstream)
    return service


@pytest.mark.parametrize("version", ["2025-03-26", "2025-06-18", "2025-11-25"])
def test_oauth_gateway_actual_options_discovery(client, app, actual_options, version):
    _, tokens = access(client, SCOPES)
    headers = {
        "Authorization": "Bearer " + tokens["access_token"],
        "Accept": "application/json, text/event-stream",
    }
    response = client.post(
        MCP_PATH,
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": version,
                "capabilities": {},
                "clientInfo": {"name": "isolated-client", "version": "fixture"},
            },
        },
    )
    assert response.status_code == 200, response.text
    value = response.json()
    assert "error" not in value, value
    negotiated = value["result"]["protocolVersion"]
    headers["MCP-Protocol-Version"] = negotiated
    notification = client.post(
        MCP_PATH, headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"}
    )
    assert notification.status_code == 202 and notification.content == b""
    listing = client.post(
        MCP_PATH,
        headers=headers,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    assert listing.status_code == 200, listing.text
    catalog = listing.json()["result"]["tools"]
    assert {t["name"] for t in catalog} == {t.name for t in TOOLS}
    for tool in catalog:
        Draft202012Validator.check_schema(tool["inputSchema"])
        Draft202012Validator.check_schema(tool["outputSchema"])
    actual_options.guard.current.assert_not_awaited()
    actual_options.guard.guard.assert_not_awaited()
    actual_options.start.assert_not_awaited()
    actual_options.read.assert_not_awaited()
    print(
        json.dumps(
            {
                "requested": version,
                "negotiated": negotiated,
                "tools": len(catalog),
                "response_bytes": len(listing.content),
            }
        )
    )


def test_unavailable_options_is_not_oauth_failure(client, app):
    _, tokens = access(client)
    app.state.options_service_resolver.resolve = AsyncMock(
        return_value=SimpleNamespace(base_url="")
    )
    response = client.post(
        MCP_PATH,
        headers={"Authorization": "Bearer " + tokens["access_token"]},
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
    )
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "OPTIONS_UNAVAILABLE"


def test_native_secret_mismatch_is_not_a_scope_bypass(client, app):
    _, tokens = access(client)
    service = SimpleNamespace(read=AsyncMock(), start=AsyncMock())
    upstream = options_app(
        service, jwt_secret="different-isolated-fixture-secret", worker_enabled=False
    )
    app.state.options_service_transport = httpx.ASGITransport(app=upstream)
    response = client.post(
        MCP_PATH,
        headers={"Authorization": "Bearer " + tokens["access_token"]},
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
    )
    assert response.status_code == 401
    assert response.json()["error"] == "invalid_token"
    service.read.assert_not_awaited()
    service.start.assert_not_awaited()


def test_unified_gateway_trade_idea_scope_and_exact_operation_consent(client, app, actual_options):
    from src.server.local_automation import router
    from src.server.local_mcp_protocol import SERVER_INFO_META
    from src.server.local_mcp_policy import AUTOMATION_PATH
    from src.server.operation_registry import legacy_ceiling, operations
    from tests.test_local_automation import delegated, modern_rpc, rpc
    from tests.test_local_mcp_oauth import ORIGIN

    app.include_router(router)
    tool = 'local_options_trade_idea'
    connect = ('local-runtime:connect','local-options:connect')
    prepare = (*connect,'local-options:prepare')
    operation = operations()[tool]
    assert operation['contract']['path'] == '/options-api/v1/research/trade-idea'
    assert set(operation['scopes']) == {'local-options:connect','local-options:prepare'}
    assert operation['id'] not in legacy_ceiling(prepare, ORIGIN+AUTOMATION_PATH)
    body = dict(underlying='AAPL',expiry_from='2026-11-05',expiry_to='2026-11-06',
                strategy_leg_counts=[1,2],intent='解释这条合成的交易想法')
    arguments = dict(body=body, idempotency_key='unified-trade-idea-test')
    _, read = delegated(client, scopes=(*connect,'local-options:read'))
    visible = rpc(client, read, method='tools/list').json()['result']['tools']
    assert tool not in {item['name'] for item in visible}
    assert rpc(client, read, tool, arguments).status_code == 403

    _, allowed = delegated(client, scopes=prepare)
    catalog = {item['name']:item for item in rpc(client, allowed, method='tools/list').json()['result']['tools']}
    assert catalog[tool]['annotations']['readOnlyHint'] is True
    result = rpc(client, allowed, tool, arguments).json()['result']['structuredContent']
    assert result['ok'] and result['data']['status'] == 'NO_PROFILE'
    assert result['data']['execution_authority'] is False
    modern = modern_rpc(client, allowed, 'tools/call', name=tool, arguments=arguments)
    assert modern.status_code == 200
    adapted = modern.json()['result']
    assert adapted['resultType'] == 'complete'
    assert adapted['_meta'][SERVER_INFO_META]['name'] == 'ati-local-automation'
    assert adapted['structuredContent']['data']['status'] == result['data']['status']
    assert 'options_upstream' in modern.headers['server-timing']
    assert 'local_options_submit_direct_order' not in catalog
    assert rpc(client, allowed, 'local_options_submit_direct_order', {}).status_code == 403
    actual_options.start.assert_not_awaited()


def test_unified_discovery_builds_operation_contracts_once_per_owner(client, app, actual_options, monkeypatch):
    from src.server import operation_registry
    from src.server.local_automation import router
    from tests.test_local_automation import delegated, rpc

    app.include_router(router)
    scopes = ('local-runtime:connect', 'local-runtime:read', 'local-options:connect', 'local-options:read')
    _, tokens = delegated(client, scopes=scopes)
    builds = Mock(wraps=operation_registry.operations)
    monkeypatch.setattr(operation_registry, 'operations', builds)
    response = rpc(client, tokens, method='tools/list')
    assert response.status_code == 200
    names = {item['name'] for item in response.json()['result']['tools']}
    assert 'local_options_context' in names and 'local_runtime_status' in names
    assert 'local_options_submit_direct_order' not in names
    assert builds.call_count <= 2
