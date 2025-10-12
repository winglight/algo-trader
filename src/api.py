"""Compatibility FastAPI application entry point.

This module mirrors the previous ``src.api`` import path so that existing
``uvicorn`` commands like ``uvicorn src.api:app`` continue to work after the
application factory was moved to ``src.server.application``.
"""

from __future__ import annotations

from .server.application import create_app

app = create_app()

__all__ = ["app", "create_app"]
