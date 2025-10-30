"""AI Model Ops service package."""

from importlib import import_module
from typing import Any

__all__ = ["router", "app", "create_app"]


def __getattr__(name: str) -> Any:
    if name not in __all__:
        raise AttributeError(name)
    module_name = "src.ai_model_ops.api" if name == "router" else "src.ai_model_ops.main"
    module = import_module(module_name)
    value = getattr(module, name)
    globals()[name] = value
    return value
