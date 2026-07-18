"""Dynamic broker adapter loading."""

from __future__ import annotations

import importlib
from typing import Any, Mapping

from ati_shared_sdk.common.broker.adapter import BrokerAdapter
from algo_trader_broker_sdk.contract_testing import assert_manifest_compatible

DEFAULT_ADAPTER_ENTRYPOINT = "src.broker_adapters.sim:create_adapter"


def load_adapter(entrypoint: str | None, settings: Mapping[str, Any]) -> BrokerAdapter:
    target = (entrypoint or DEFAULT_ADAPTER_ENTRYPOINT).strip()
    if not target:
        target = DEFAULT_ADAPTER_ENTRYPOINT
    if ":" not in target:
        raise ValueError("Broker adapter entrypoint must be formatted as module:function")
    module_name, factory_name = target.split(":", 1)
    module = importlib.import_module(module_name)
    factory = getattr(module, factory_name, None)
    if not callable(factory):
        raise ValueError(f"Broker adapter factory is not callable: {target}")
    adapter = factory(settings)
    for attr in ("start", "close", "capabilities", "manifest"):
        if not hasattr(adapter, attr):
            raise TypeError(f"Broker adapter loaded from {target} is missing {attr}()")
    assert_manifest_compatible(adapter.manifest())
    return adapter
