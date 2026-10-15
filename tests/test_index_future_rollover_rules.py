from datetime import date, datetime, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType
import sys

import pytest

if sys.version_info < (3, 10):
    pytest.skip("requires Python 3.10+", allow_module_level=True)


from ati_shared_sdk.common.broker.contract_builder import ContractParams, _nearest_quarterly_expiry
from ati_shared_sdk.common.broker.instrument_factory import BrokerContractFactory


def test_quarterly_expiry_rolls_on_monday_new_york_boundary():
    assert _nearest_quarterly_expiry(today=date(2026, 6, 14)) == "20260619"
    assert _nearest_quarterly_expiry(today=date(2026, 6, 15)) == "20260918"


def test_quarterly_expiry_offset_is_applied_after_rollover():
    assert _nearest_quarterly_expiry(today=date(2026, 6, 15), offset=1) == "20261218"


def test_reference_date_uses_new_york_timezone_before_rollover():
    factory = BrokerContractFactory()
    result = factory.build(
        ContractParams(
            symbol="MNQ",
            sec_type="FUT",
            metadata={"reference_date": "2026-06-15T02:00:00+00:00"},
        )
    )
    assert result.contract.lastTradeDateOrContractMonth == "20260619"


def test_reference_date_uses_new_york_timezone_at_rollover():
    factory = BrokerContractFactory()
    result = factory.build(
        ContractParams(
            symbol="MNQ",
            sec_type="FUT",
            metadata={"reference_date": datetime(2026, 6, 15, 4, tzinfo=timezone.utc)},
        )
    )
    assert result.contract.lastTradeDateOrContractMonth == "20260918"
