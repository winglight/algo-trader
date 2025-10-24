"""ASGI entrypoint for running the news sentiment service."""

from __future__ import annotations

from .application import create_app


app = create_app()


__all__ = ["app", "create_app"]
