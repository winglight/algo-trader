"""Strategy Studio standalone service."""

from typing import Any


def __getattr__(name: str) -> Any:
    if name == "create_app":
        from .application import create_app

        return create_app
    raise AttributeError(name)

__all__ = ["create_app"]
