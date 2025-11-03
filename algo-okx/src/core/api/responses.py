"""Utilities for applying a consistent response envelope."""

from __future__ import annotations

import json
from typing import Any, Callable

from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.responses import JSONResponse, Response

__all__ = ["EnvelopeAPIRoute", "configure_response_envelope"]


def _decode_response_body(response: Response) -> Any | None:
    media_type = (response.media_type or "").lower()
    if "application/json" not in media_type:
        return None
    body = getattr(response, "body", None)
    if body in (None, b"", ""):
        return None
    if isinstance(body, bytes):
        raw = body.decode(response.charset or "utf-8")
    else:
        raw = str(body)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def _should_wrap(response: Response, content: Any | None) -> bool:
    if response.status_code >= 400:
        return False
    if content is None:
        return False
    if isinstance(content, dict) and "success" in content:
        return False
    return True


def _wrap_response(response: Response, content: Any) -> Response:
    envelope = {"success": True, "data": content}
    wrapped = JSONResponse(envelope, status_code=response.status_code)

    # Preserve headers that are not automatically controlled by JSONResponse.
    preserved_headers = [
        (name, value)
        for name, value in response.raw_headers
        if name.lower() not in {b"content-length", b"content-type"}
    ]
    wrapped.raw_headers.extend(preserved_headers)

    if response.background is not None:
        wrapped.background = response.background

    return wrapped


class EnvelopeAPIRoute(APIRoute):
    """APIRoute implementation that wraps successful JSON responses."""

    def get_route_handler(self) -> Callable:
        original_route = super().get_route_handler()

        async def custom_route(*args: Any, **kwargs: Any) -> Response:
            response: Response = await original_route(*args, **kwargs)
            content = _decode_response_body(response)
            if _should_wrap(response, content):
                return _wrap_response(response, content)
            return response

        return custom_route


def configure_response_envelope(app: FastAPI) -> None:
    """Ensure all routes registered on the app use the envelope route class."""

    app.router.route_class = EnvelopeAPIRoute
