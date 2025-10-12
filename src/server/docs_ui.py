"""Utilities for configuring API documentation user interfaces."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.openapi.docs import get_redoc_html
from fastapi.responses import HTMLResponse

__all__ = ["configure_redoc_docs", "DEFAULT_REDOC_JS_URL"]

DEFAULT_REDOC_JS_URL = "https://cdn.redoc.ly/redoc/latest/bundles/redoc.standalone.js"


def configure_redoc_docs(
    app: FastAPI,
    *,
    docs_url: str | None,
    openapi_url: str,
    title: str | None = None,
    redoc_js_url: str = DEFAULT_REDOC_JS_URL,
) -> None:
    """Mount a ReDoc UI powered by Redocly for the application OpenAPI spec.

    Parameters
    ----------
    app:
        The FastAPI application to configure.
    docs_url:
        The URL path where the documentation should be served. If ``None`` the
        documentation UI is not mounted.
    openapi_url:
        Location of the OpenAPI document exposed by the application.
    title:
        Optional page title. When omitted a generic "API documentation" title is
        used.
    redoc_js_url:
        URL of the Redocly bundle to embed. Defaults to the latest Redocly CDN
        build.
    """

    if not docs_url:
        return

    page_title = f"{title} API documentation" if title else "API documentation"

    async def redoc_handler() -> HTMLResponse:
        return get_redoc_html(
            openapi_url=openapi_url,
            title=page_title,
            redoc_js_url=redoc_js_url,
        )

    app.add_api_route(
        docs_url,
        redoc_handler,
        methods=["GET"],
        include_in_schema=False,
        name="redoc_docs",
    )
