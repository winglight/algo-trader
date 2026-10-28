"""No production requests: distinguish Gateway admission from protocol probes."""

# ruff: noqa: F811 -- imported pytest fixtures are intentionally parameter names.
import logging
import re
from fastapi import HTTPException

import pytest
from tests.test_local_mcp_discovery_integration import app, base_app, actual_options
from tests.test_local_mcp_oauth import client, access, MCP_PATH, SCOPES

LOGGER = "src.server.local_mcp_oauth"
PROBE = {"jsonrpc": "2.0", "id": 42, "method": "server/discover", "params": {}}
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18"},
}


def request(client, token=None, payload=PROBE, **kwargs):
    return client.post(
        MCP_PATH,
        json=payload,
        headers={"Authorization": "Bearer " + token} if token else {},
        **kwargs,
    )


def records(caplog):
    return [r.getMessage() for r in caplog.records if r.name == LOGGER]


def test_modern_probe_is_local_protocol_error_not_reauthorization(
    client, app, actual_options, caplog
):
    _, tokens = access(client)
    app.state.options_service_resolver.resolve.reset_mock()
    with caplog.at_level(logging.INFO, logger=LOGGER):
        reply = request(client, tokens["access_token"])
    assert reply.status_code == 400
    assert reply.json() == {
        "jsonrpc": "2.0",
        "id": 42,
        "error": {"code": -32601, "message": "Method not found; this endpoint uses initialize."},
    }
    assert "www-authenticate" not in reply.headers
    assert reply.headers["cache-control"] == "no-store"
    app.state.options_service_resolver.resolve.assert_not_awaited()
    actual_options.read.assert_not_awaited()
    actual_options.start.assert_not_awaited()
    assert "reason=protocol_not_supported" in records(caplog)[-1]
    assert "rpc_method=server/discover" in records(caplog)[-1]
    # Existing token/grant stays usable, with no new consent or scope change.
    assert request(client, tokens["access_token"], INIT).status_code == 200


@pytest.mark.parametrize(
    "case, expected_status, reason",
    [
        ("no_token", 401, "invalid_token"),
        ("invalid_token", 401, "invalid_token"),
        ("unknown_rpc", 403, "unrecognized_request"),
        ("unknown_tool", 403, "unrecognized_request"),
        ("missing_trade", 403, "insufficient_scope"),
        ("binding", 403, "local_mcp_binding_required"),
        ("eula", 403, "eula_acceptance_required"),
        ("membership", 401, "invalid_token"),
    ],
)
def test_gateway_refusal_reasons_remain_closed(client, app, caplog, case, expected_status, reason):
    _, tokens = access(client)
    token, payload = tokens["access_token"], dict(PROBE)
    if case == "no_token":
        token = None
    if case == "invalid_token":
        token = "lmcp_invalid_fixture"
    if case == "unknown_rpc":
        payload["method"] = "future/execute"
    if case == "unknown_tool":
        payload.update(method="tools/call", params={"name": "future_execute", "arguments": {}})
    if case == "missing_trade":
        payload.update(method="tools/call", params={"name": "local_options_start", "arguments": {}})
    if case in {"binding", "eula", "membership"}:
        manager = app.state.license_manager
        state = manager.load_state()
        if case == "binding":
            state["runtime_lease"]["tenant_id"] = ""
        if case == "eula":
            state["eula"]["records"] = []
        if case == "membership":
            state["runtime_lease"]["entitlements"]["local_trading.monitoring.enabled"] = False
        manager.save_state(state)
    app.state.options_service_resolver.resolve.reset_mock()
    with caplog.at_level(logging.INFO, logger=LOGGER):
        reply = request(client, token, payload)
    assert reply.status_code == expected_status, reply.text
    assert "reason=" + reason in records(caplog)[-1]
    assert re.fullmatch(r"[0-9a-f]{32}", reply.headers["x-ati-mcp-request-id"])
    app.state.options_service_resolver.resolve.assert_not_awaited()
    assert app.state.seen == []


@pytest.mark.parametrize(
    "payload",
    [
        {"jsonrpc": "2.0", "method": "server/discover"},
        {"jsonrpc": "2.0", "id": True, "method": "server/discover"},
        {"jsonrpc": "2.0", "id": 2, "method": "server/discover", "params": []},
        {"jsonrpc": "1.0", "id": 2, "method": "server/discover"},
    ],
)
def test_malformed_probe_never_dispatches(client, app, payload):
    _, tokens = access(client)
    reply = request(client, tokens["access_token"], payload)
    assert reply.status_code == 403 and reply.json()["error"] == "insufficient_scope"
    assert app.state.seen == []


def test_diagnostics_do_not_log_caller_values(client, app, caplog):
    _, tokens = access(client, SCOPES)
    marker = "private_marker_not_for_logging"
    with caplog.at_level(logging.INFO, logger=LOGGER):
        reply = client.post(
            MCP_PATH + "?query=" + marker,
            headers={
                "Authorization": "Bearer " + tokens["access_token"],
                "X-Request-Id": marker,
                "Cookie": "private=" + marker,
            },
            json={"jsonrpc": "2.0", "id": marker, "method": marker, "params": {"token": marker}},
        )
    logged = "\n".join(records(caplog))
    assert reply.status_code == 403
    assert marker not in logged and tokens["access_token"] not in logged
    assert tokens["refresh_token"] not in logged and "fixture-owner" not in logged
    assert "rpc_method=unknown" in logged and "auth_class=local_oauth" in logged
    assert reply.headers["x-ati-mcp-request-id"] in logged


def test_native_fixed_failure_code_logs_without_exception_message(client, app, caplog, monkeypatch):
    from src.server import local_mcp_oauth

    _, tokens = access(client)
    marker = "native_exception_private_canary"

    async def denied(*args):
        raise HTTPException(
            403, detail={"code": "cloud_subscription_upgrade_required", "message": marker}
        )

    monkeypatch.setattr(local_mcp_oauth, "native_admission", denied)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        reply = request(client, tokens["access_token"])
    assert reply.status_code == 403
    assert marker not in "\n".join(records(caplog))
    assert "reason=cloud_subscription_upgrade_required" in records(caplog)[-1]
    assert app.state.seen == []
