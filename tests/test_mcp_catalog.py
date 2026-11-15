"""Catalog transport regression tests; no services, accounts or trading."""
import asyncio
import json
from copy import deepcopy

import pytest
from fastapi.responses import JSONResponse, StreamingResponse

from src.server import mcp_catalog

TOOL = {
    "name": "local_options_selection_prices",
    "description": "Read-only pricing contract fixture.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "body": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "gex_observation_scope": {
                        "enum": ["FULL_CHAIN", "COMPLETE_OBSERVATIONS"],
                        "default": "FULL_CHAIN", "type": "string",
                    },
                    "gex_quote_source": {
                        "enum": ["A", "B"], "default": "B", "type": "string",
                    },
                    "legs": {"$ref": "#/$defs/Legs"},
                },
            },
        },
        "$defs": {"Legs": {"type": "array", "minItems": 1, "maxItems": 4}},
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": True},
}


@pytest.mark.parametrize("buffered", [True, False])
def test_catalog_preserves_native_schema_and_metadata(buffered):
    document = {"jsonrpc": "2.0", "id": 2, "result": {"tools": [TOOL]}}
    async def chunks():
        raw = json.dumps(document).encode()
        yield raw[:21]
        yield raw[21:]
    response = JSONResponse(document) if buffered else StreamingResponse(chunks())
    assert asyncio.run(mcp_catalog.read_options_catalog(response)) == [TOOL]


def test_each_read_observes_updated_native_schema():
    old = deepcopy(TOOL)
    old["inputSchema"]["properties"]["body"]["properties"].pop("gex_quote_source")
    async def read():
        first = await mcp_catalog.read_options_catalog(JSONResponse({"result": {"tools": [old]}}))
        second = await mcp_catalog.read_options_catalog(JSONResponse({"result": {"tools": [TOOL]}}))
        return first, second
    first, second = asyncio.run(read())
    assert "gex_quote_source" not in first[0]["inputSchema"]["properties"]["body"]["properties"]
    assert second == [TOOL]


@pytest.mark.parametrize("buffered", [True, False])
def test_catalog_size_bound_applies_to_both_response_types(buffered, monkeypatch):
    monkeypatch.setattr(mcp_catalog, "CATALOG_MAX_BYTES", 16)
    closed = []
    async def chunks():
        try:
            yield b"x" * 17
            pytest.fail("Do not read after exceeding the catalog bound")
        finally:
            closed.append(True)
    response = JSONResponse({"result": {"tools": [TOOL]}}) if buffered else StreamingResponse(chunks())
    with pytest.raises(ValueError, match="catalog_too_large"):
        asyncio.run(mcp_catalog.read_options_catalog(response))
    assert closed == ([] if buffered else [True])


@pytest.mark.parametrize("document", [
    {"error": {"code": -32603}},
    {"result": {"tools": {}}},
    {"result": {}},
])
def test_invalid_upstream_catalog_is_rejected(document):
    with pytest.raises((ValueError, KeyError, TypeError)):
        asyncio.run(mcp_catalog.read_options_catalog(JSONResponse(document)))


@pytest.mark.parametrize("buffered", [True, False])
def test_upstream_http_errors_are_not_catalogs(buffered):
    document = {"result": {"tools": [TOOL]}}
    async def chunks():
        yield json.dumps(document)
    response = JSONResponse(document, status_code=503) if buffered else StreamingResponse(chunks(), status_code=503)
    with pytest.raises(ValueError, match="options_unavailable"):
        asyncio.run(mcp_catalog.read_options_catalog(response))


def test_stream_is_closed_if_catalog_json_is_invalid():
    closed = []
    async def chunks():
        try:
            yield "not JSON"
        finally:
            closed.append(True)
    with pytest.raises(ValueError):
        asyncio.run(mcp_catalog.read_options_catalog(StreamingResponse(chunks())))
    assert closed == [True]


def test_valid_utf8_text_chunks_are_supported():
    async def chunks():
        yield '{"result":{"tools":[{"name":"local_options_selection_prices","description":"定价"}]}}'
    value = asyncio.run(mcp_catalog.read_options_catalog(StreamingResponse(chunks())))
    assert value[0]["description"] == "定价"
