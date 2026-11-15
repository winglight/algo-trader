"""Real OAuth -> unified Gateway -> Options catalog proxy; synthetic upstream only."""
# ruff: noqa: F811 -- imported pytest fixtures are intentionally parameter names.
import json
from copy import deepcopy

import httpx
import pytest

from tests.test_local_automation import app, client, delegated, hub, rpc  # noqa: F401 -- pytest fixture dependencies
from tests.test_mcp_catalog import TOOL

SCOPES = (
    "local-runtime:connect", "local-runtime:read",
    "local-options:connect", "local-options:prepare",
)


def upstream(hub, tools, *, status=200):
    observed = []
    def respond(request):
        payload = json.loads(request.content)
        assert request.url.path == "/options-api/v1/mcp"
        assert payload["method"] == "tools/list"
        observed.append(payload)
        return httpx.Response(status, json={"jsonrpc": "2.0", "id": payload["id"], "result": {"tools": tools}})
    hub.state.options_service_transport = httpx.MockTransport(respond)
    return observed


def test_delegated_buffered_catalog_preserves_pricing_schema(client, hub):
    observed = upstream(hub, [deepcopy(TOOL)])
    _, tokens = delegated(client, SCOPES)
    response = rpc(client, tokens, method="tools/list")
    assert response.status_code == 200, response.text
    value = response.json()["result"]
    assert "ati/optionsCatalogUnavailable" not in value.get("_meta", {})
    actual = next(tool for tool in value["tools"] if tool["name"] == TOOL["name"])
    assert actual == TOOL
    assert len(observed) == 1


def test_each_unified_list_reads_current_native_contract(client, hub):
    tools = [deepcopy(TOOL)]
    observed = upstream(hub, tools)
    _, tokens = delegated(client, SCOPES)
    first = rpc(client, tokens, method="tools/list").json()["result"]
    # Change the synthetic owner's contract between reads, preserving the
    # operation identity. Gateway must fetch and forward the new body schema.
    tools[0]["inputSchema"]["properties"]["body"]["properties"]["gex_quote_source"]["default"] = "A"
    second = rpc(client, tokens, method="tools/list").json()["result"]
    first_tool = next(tool for tool in first["tools"] if tool["name"] == TOOL["name"])
    second_tool = next(tool for tool in second["tools"] if tool["name"] == TOOL["name"])
    assert first_tool["inputSchema"]["properties"]["body"]["properties"]["gex_quote_source"]["default"] == "B"
    assert second_tool["inputSchema"]["properties"]["body"]["properties"]["gex_quote_source"]["default"] == "A"
    assert len(observed) == 2


def test_catalog_filtering_keeps_scope_and_consent_boundaries(client, hub):
    unconsented = {**deepcopy(TOOL), "name": "local_options_start"}
    unknown = {**deepcopy(TOOL), "name": "local_options_unreviewed"}
    observed = upstream(hub, [deepcopy(TOOL), unconsented, unknown])
    _, tokens = delegated(client, SCOPES)
    value = rpc(client, tokens, method="tools/list").json()["result"]
    names = {tool["name"] for tool in value["tools"]}
    assert TOOL["name"] in names
    assert "local_options_start" not in names
    assert "local_options_unreviewed" not in names
    assert len(observed) == 1


def test_runtime_only_grant_does_not_fetch_options_catalog(client, hub):
    observed = upstream(hub, [deepcopy(TOOL)])
    _, tokens = delegated(client)
    value = rpc(client, tokens, method="tools/list").json()["result"]
    assert not any(tool["name"].startswith("local_options_") for tool in value["tools"])
    assert observed == []


@pytest.mark.parametrize("status", [401, 503])
def test_unavailable_native_catalog_stays_explicit_without_placeholder(client, hub, status):
    upstream(hub, [deepcopy(TOOL)], status=status)
    _, tokens = delegated(client, SCOPES)
    response = rpc(client, tokens, method="tools/list")
    assert response.status_code == 200, response.text
    value = response.json()["result"]
    assert value["_meta"]["ati/optionsCatalogUnavailable"] is True
    assert not any(tool["name"].startswith("local_options_") for tool in value["tools"])
    assert "local_runtime_status" in {tool["name"] for tool in value["tools"]}
