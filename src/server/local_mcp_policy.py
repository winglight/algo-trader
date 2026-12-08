"""One explicit capability catalog; OAuth resources never share token audiences."""

import os

from ati_shared_sdk.common.options.oauth_scopes import (
    SCOPES as OPTIONS_SCOPES,
    required_scopes as option_scopes,
)

OPTIONS_PATH = "/options-api/v1/mcp"
AUTOMATION_PATH = "/automation/mcp"
RUNTIME_SCOPES = tuple(
    "local-runtime:" + name
    for name in ("connect", "read", "research", "prepare", "execute", "admin")
)
ALL_SCOPES = (*RUNTIME_SCOPES, *OPTIONS_SCOPES)
DEFAULT_RUNTIME_SCOPES = RUNTIME_SCOPES[:3]


# Canonical paths and exact issuer comparison are mandatory, including at refresh.
def resource_policy(resource, issuer):
    if resource == issuer + OPTIONS_PATH:
        return OPTIONS_SCOPES, "local-options:connect"
    if resource == issuer + AUTOMATION_PATH:
        return ALL_SCOPES, "local-runtime:connect"
    return (), ""


def required_scopes(payload):
    if (
        not isinstance(payload, dict)
        or payload.get("jsonrpc") != "2.0"
        or not isinstance(payload.get("params", {}), dict)
    ):
        return None
    method = payload.get("method")
    if not isinstance(method, str):
        return None
    if method != "notifications/initialized" and type(payload.get("id")) not in (str, int):
        return None
    if method == "notifications/initialized" and "id" in payload:
        return None
    base = frozenset({"local-runtime:connect"})
    if method in {
        "initialize",
        "ping",
        "server/discover",
        "notifications/initialized",
        "tools/list",
        "resources/list",
        "resources/templates/list",
        "prompts/list",
    }:
        return base
    if method != "tools/call" or type(payload.get("id")) not in (str, int):
        return None
    name = payload.get("params", {}).get("name")
    if not isinstance(name, str):
        return None
    from .local_automation import TOOL_SCOPES

    if name in TOOL_SCOPES:
        return base | frozenset(TOOL_SCOPES[name])
    needed = option_scopes(payload)
    return base | needed if needed else None


def mcp_enabled():
    """Explicit deployment switch, independent of AI or Copilot availability."""
    return os.environ.get("ATI_MCP_ENABLED", "true").strip().lower() == "true"


def available_scopes():
    if not mcp_enabled():
        return frozenset()
    if os.environ.get("ATI_OPTIONS_ENABLED", "true").strip().lower() != "true":
        return frozenset(RUNTIME_SCOPES)
    return frozenset(ALL_SCOPES)
