"""Compatibility module exposing the AI Model Ops application factory."""

from __future__ import annotations

from .application import create_app


app = create_app()


__all__ = ["app", "create_app"]

