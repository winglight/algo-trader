"""Static Python plugin loader for ``CodeInjectionSpec``."""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from typing import Any, Callable

from src.common.schemas import CodeInjectionSpec


@dataclass(frozen=True, slots=True)
class LoadedStrategyPlugin:
    plugin_id: str
    version: str
    callable_name: str
    module_path: str
    static_load: bool
    handler: Callable[..., Any]


class StaticPluginLoader:
    """Loads StrategySpec plugins as regular Python modules."""

    def load(self, spec: CodeInjectionSpec) -> dict[str, LoadedStrategyPlugin]:
        plugins: dict[str, LoadedStrategyPlugin] = {}
        for plugin in spec.plugins:
            module = importlib.import_module(plugin.module_path)
            handler = getattr(module, plugin.callable_name)
            plugins[plugin.plugin_id] = LoadedStrategyPlugin(
                plugin_id=plugin.plugin_id,
                version=plugin.version,
                callable_name=plugin.callable_name,
                module_path=plugin.module_path,
                static_load=plugin.static_load,
                handler=handler,
            )
        return plugins
