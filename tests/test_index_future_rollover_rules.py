from datetime import date, datetime, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType
import sys

import pytest

if sys.version_info < (3, 10):
    pytest.skip("requires Python 3.10+", allow_module_level=True)


def _load_contract_builder_module():
    class _BaseContract:
        def __init__(self, *args, **kwargs):
            for key, value in kwargs.items():
                setattr(self, key, value)

    fake_ib_async = ModuleType("ib_async")
    for name in (
        "Bond",
        "CFD",
        "Commodity",
        "Contract",
        "Crypto",
        "Forex",
        "Future",
        "FuturesOption",
        "Index",
        "Option",
        "Stock",
    ):
        setattr(fake_ib_async, name, type(name, (_BaseContract,), {}))
    previous_ib_async = sys.modules.get("ib_async")
    sys.modules["ib_async"] = fake_ib_async

    module_path = Path(__file__).resolve().parents[1] / "src" / "ib" / "contract_builder.py"
    spec = spec_from_file_location("tests.contract_builder_under_test", module_path)
    assert spec and spec.loader
    module = module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
        if previous_ib_async is None:
            sys.modules.pop("ib_async", None)
        else:
            sys.modules["ib_async"] = previous_ib_async
    return module


_contract_builder = _load_contract_builder_module()
ContractParams = _contract_builder.ContractParams
IBContractFactory = _contract_builder.IBContractFactory
_nearest_quarterly_expiry = _contract_builder._nearest_quarterly_expiry


def test_quarterly_expiry_rolls_on_monday_new_york_boundary():
    assert _nearest_quarterly_expiry(today=date(2026, 6, 14)) == "20260619"
    assert _nearest_quarterly_expiry(today=date(2026, 6, 15)) == "20260918"


def test_quarterly_expiry_offset_is_applied_after_rollover():
    assert _nearest_quarterly_expiry(today=date(2026, 6, 15), offset=1) == "20261218"


def test_reference_date_uses_new_york_timezone_before_rollover():
    factory = IBContractFactory()
    result = factory.build(
        ContractParams(
            symbol="MNQ",
            sec_type="FUT",
            metadata={"reference_date": "2026-06-15T02:00:00+00:00"},
        )
    )
    assert result.contract.lastTradeDateOrContractMonth == "20260619"


def test_reference_date_uses_new_york_timezone_at_rollover():
    factory = IBContractFactory()
    result = factory.build(
        ContractParams(
            symbol="MNQ",
            sec_type="FUT",
            metadata={"reference_date": datetime(2026, 6, 15, 4, tzinfo=timezone.utc)},
        )
    )
    assert result.contract.lastTradeDateOrContractMonth == "20260918"
