from __future__ import annotations

from datetime import time

import pytest

from src.strategies.scanner_strategy import GenericScannerStrategy
from src.strategy.scanner.models import ScannerScheduleConfig, ScannerSubscriptionSpec


def _build_schedule() -> ScannerScheduleConfig:
    return ScannerScheduleConfig(
        frequency="daily",
        time_of_day=time(9, 45),
        timezone="America/New_York",
    )


def _build_spec() -> ScannerSubscriptionSpec:
    return ScannerSubscriptionSpec(
        instrument="stk",
        location_code="STK.US.MAJOR",
        scan_code="TOP_PERC_GAIN",
        number_of_rows=25,
        filters={"volumeAbove": 600_000, "priceAbove": 3.5},
        options={"foo": "bar"},
    )


def test_generic_scanner_strategy_serialises_profile_and_tags() -> None:
    strategy = GenericScannerStrategy(
        scanner_spec=_build_spec(),
        schedule=_build_schedule(),
        scanner_filters={"avgVolumeAbove": 450_000},
        scanner_options={"baz": True},
        child_strategy_type="scanner-child",
        child_parameters={"symbol": "ES"},
        max_children=4,
        selection_limit=3,
    )

    assert isinstance(strategy.scanner_spec, ScannerSubscriptionSpec)
    assert strategy.scanner_spec.instrument == "STK"
    assert strategy.scanner_spec.filters["avgVolumeAbove"] == 450_000
    assert strategy.scanner_spec.options["baz"] is True

    profile = strategy.scanner_profile
    assert profile["instrument"] == "STK"
    assert profile["filters"]["volumeAbove"] == 600_000
    assert profile["filters"]["avgVolumeAbove"] == 450_000
    assert profile["options"]["foo"] == "bar"
    assert profile["options"]["baz"] is True

    assert strategy.scanner_tag_filters == {
        "volumeAbove": 600_000,
        "priceAbove": 3.5,
        "avgVolumeAbove": 450_000,
    }

    filter_definitions = strategy.describe_scanner_filters()
    assert any(entry["name"] == "volumeAbove" for entry in filter_definitions)
    assert any(entry["name"] == "avgVolumeAbove" for entry in filter_definitions)


@pytest.mark.parametrize(
    "payload",
    [
        {
            "instrument": "FUT",
            "location_code": "FUT.GLOBEX",
            "scan_code": "HOT_BY_VOLUME",
            "number_of_rows": 10,
            "filters": {"volumeAbove": 1_250_000, "sector": "TECH"},
        },
        ScannerSubscriptionSpec(
            instrument="FUT",
            location_code="FUT.GLOBEX",
            scan_code="HOT_BY_VOLUME",
            number_of_rows=10,
            filters={"volumeAbove": 1_250_000, "sector": "TECH"},
        ),
    ],
)
def test_apply_scanner_profile_refreshes_tag_filters(payload: object) -> None:
    strategy = GenericScannerStrategy(
        scanner_spec=_build_spec(),
        schedule=_build_schedule(),
        max_children=3,
        selection_limit=3,
    )

    updated = strategy.apply_scanner_profile(payload)
    assert isinstance(updated, ScannerSubscriptionSpec)
    assert strategy.scanner_spec is updated
    assert strategy.scanner_tag_filters == {
        "volumeAbove": 1_250_000,
        "sector": "TECH",
    }
    assert strategy.scanner_profile["filters"]["sector"] == "TECH"
    assert strategy.scanner_profile["filters"]["volumeAbove"] == 1_250_000
