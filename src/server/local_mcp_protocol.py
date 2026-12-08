"""Stateless HTTP requests for the modern MCP protocol on the unified Gateway."""

from base64 import b64decode
from gzip import compress
import json

from fastapi.responses import JSONResponse, Response

VERSION = "2026-07-28"
LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
VERSION_META = "io.modelcontextprotocol/protocolVersion"
CAPABILITIES_META = "io.modelcontextprotocol/clientCapabilities"
SERVER_INFO_META = "io.modelcontextprotocol/serverInfo"
CONNECT_METHODS = frozenset({"server/discover", "ping", "tools/list"})


def request_metadata(payload):
    params = payload.get("params") if isinstance(payload, dict) else None
    meta = params.get("_meta") if isinstance(params, dict) else None
    return meta if isinstance(meta, dict) else {}


def is_modern(request, payload=None):
    version = request.headers.get("mcp-protocol-version")
    return bool(version and version not in LEGACY_VERSIONS) or VERSION_META in request_metadata(payload)


def _error(payload, status, code, message, *, data=None):
    identity = payload.get("id") if isinstance(payload, dict) else None
    if type(identity) not in (str, int):
        identity = None
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return JSONResponse(
        {"jsonrpc": "2.0", "id": identity, "error": error},
        status_code=status, headers={"Cache-Control": "no-store"},
    )


def _header_name(value):
    if value.startswith("=?base64?") and value.endswith("?="):
        try:
            return b64decode(value[9:-2], validate=True).decode("utf-8")
        except (ValueError, UnicodeError):
            return None
    return value


def validate(request, payload):
    if (
        not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0"
        or type(payload.get("id")) not in (str, int) or not isinstance(payload.get("method"), str)
    ):
        return _error(payload, 400, -32600, "Invalid request")
    method = payload["method"]
    meta = request_metadata(payload)
    version = meta.get(VERSION_META)
    if not isinstance(version, str) or not isinstance(meta.get(CAPABILITIES_META), dict):
        return _error(payload, 400, -32602, "Required MCP request metadata is missing or malformed")
    if (request.headers.getlist("mcp-protocol-version") != [version]
            or request.headers.getlist("mcp-method") != [method]):
        return _error(payload, 400, -32020, "MCP request headers do not match the request body")
    if version != VERSION:
        return _error(payload, 400, -32022, "Unsupported protocol version",
                      data={"supported": [VERSION, *LEGACY_VERSIONS], "requested": version})
    if method == "tools/call":
        name = payload["params"].get("name")
        if not isinstance(name, str) or not name:
            return _error(payload, 400, -32602, "A tool name is required")
        names = request.headers.getlist("mcp-name")
        if len(names) != 1 or _header_name(names[0]) != name:
            return _error(payload, 400, -32020, "Mcp-Name does not match the request body")
    return None


def unknown_method(payload):
    return _error(payload, 404, -32601, "Method not found")


def complete(request, result):
    return {
        **result,
        "resultType": "complete",
        "_meta": {
            **result.get("_meta", {}),
            SERVER_INFO_META: {"name": "ati-local-automation", "version": request.app.state.settings.version},
        },
    }


def discovery(request, identity):
    result = complete(request, {
        "supportedVersions": [VERSION, *LEGACY_VERSIONS], "capabilities": {"tools": {}},
        "ttlMs": 300000, "cacheScope": "private",
    })
    return JSONResponse({"jsonrpc": "2.0", "id": identity, "result": result},
                        headers={"Cache-Control": "private, max-age=300", "Vary": "Authorization"})


def _accepts_gzip(request):
    for entry in request.headers.get("accept-encoding", "").split(","):
        coding, _, parameters = entry.partition(";")
        if coding.strip().lower() == "gzip":
            if not parameters:
                return True
            field, _, weight = parameters.strip().partition("=")
            try:
                return field.strip() == "q" and 0 < float(weight) <= 1
            except ValueError:
                return False
    return False


def tool_catalog(request, identity, result):
    # A degraded catalog is refreshed immediately. OAuth consent and product
    # rights are still checked when invoking every tool, even after discovery.
    ttl = 0 if result.get("_meta", {}).get("ati/optionsCatalogUnavailable") else 60
    result = complete(request, {**result, "ttlMs": ttl * 1000, "cacheScope": "private"})
    headers = {"Cache-Control": f"private, max-age={ttl}", "Vary": "Authorization, Accept-Encoding"}
    response = JSONResponse({"jsonrpc": "2.0", "id": identity, "result": result}, headers=headers)
    if len(response.body) < 1024 or not _accepts_gzip(request):
        return response
    return Response(compress(response.body, compresslevel=3, mtime=0), media_type="application/json",
                    headers={**headers, "Content-Encoding": "gzip"})


def complete_proxied_response(request, response):
    media_type = response.headers.get("content-type", "").split(";", 1)[0]
    if response.status_code != 200 or media_type.lower() != "application/json":
        return response
    try:
        payload = json.loads(response.body)
    except (ValueError, UnicodeError):
        return response
    if not isinstance(payload, dict) or not isinstance(payload.get("result"), dict):
        return response
    payload["result"] = complete(request, payload["result"])
    headers = {key: value for key, value in response.headers.items()
               if key not in {"content-length", "content-type"}}
    return JSONResponse(payload, headers=headers)
