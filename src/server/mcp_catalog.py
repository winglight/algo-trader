"""Read a bounded native Options MCP catalog without changing its schemas."""
import json

CATALOG_MAX_BYTES = 4 * 1024 * 1024


async def read_options_catalog(response):
    # Delegated Options discovery returns a buffered JSONResponse after consent
    # filtering. Other transports may still return a StreamingResponse.
    raw = bytearray()
    iterator = getattr(response, "body_iterator", None)
    if iterator is None:
        raw.extend(response.body)
        if len(raw) > CATALOG_MAX_BYTES:
            raise ValueError("catalog_too_large")
    else:
        try:
            async for chunk in iterator:
                raw.extend(chunk.encode("utf-8") if isinstance(chunk, str) else chunk)
                if len(raw) > CATALOG_MAX_BYTES:
                    raise ValueError("catalog_too_large")
        finally:
            close = getattr(iterator, "aclose", None)
            if close is not None:
                await close()
    if response.status_code != 200:
        raise ValueError("options_unavailable")
    document = json.loads(raw)
    tools = document["result"]["tools"]
    if not isinstance(tools, list):
        raise ValueError("invalid_options_catalog")
    # Forward the owner's full contract; never reconstruct a permissive schema.
    return tools
