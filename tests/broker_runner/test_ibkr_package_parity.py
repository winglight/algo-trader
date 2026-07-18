from __future__ import annotations

import importlib.util
from pathlib import Path

from src.broker_adapters.ibkr_paper.adapter import (
    IBKRPaperAdapter as CoreIBKRPaperAdapter,
    _ib_datetime_payload as core_datetime_payload,
    _map_ib_order_result as core_map_order_result,
)
from ati_shared_sdk.common.broker.dto import dataclass_to_payload


PACKAGE_ROOT = (
    Path(__file__).parents[2]
    / "adapters/packages/ibkr-paper/src/algo_trader_broker_adapter_ibkr_paper"
)


def _load_external_adapter_module():
    package_init = PACKAGE_ROOT / "__init__.py"
    spec = importlib.util.spec_from_file_location(
        "algo_trader_broker_adapter_ibkr_paper",
        package_init,
        submodule_search_locations=[str(PACKAGE_ROOT)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return sys.modules[f"{spec.name}.adapter"]


def test_external_capabilities_match_core_provider() -> None:
    external = _load_external_adapter_module()
    core_adapter = CoreIBKRPaperAdapter({}, client=object(), supervisor=object())
    package_adapter = external.IBKRPaperAdapter({}, client=object(), supervisor=object())

    assert dataclass_to_payload(package_adapter.capabilities()) == dataclass_to_payload(
        core_adapter.capabilities()
    )


def test_external_normalizers_match_core_provider() -> None:
    external = _load_external_adapter_module()
    result = type(
        "Result",
        (),
        {
            "status": "",
            "filled": 0.0,
            "remaining": 2.0,
            "rejection_reason": None,
            "order_id": 17,
            "perm_id": 91,
            "avg_fill_price": None,
            "contract": {"symbol": "MNQ"},
        },
    )()

    assert dataclass_to_payload(external._map_ib_order_result(result, open_close="O")) == (
        dataclass_to_payload(core_map_order_result(result, open_close="O"))
    )
    for value in ("20260715-13:45:00", "2026-07-15T13:45:00Z", None):
        assert external._ib_datetime_payload(value) == core_datetime_payload(value)
