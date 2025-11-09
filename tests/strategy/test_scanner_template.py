from src.strategy.registry import StrategyConfigModel, StrategyRegistry
from src.strategy.scanner.models import ScannerSubscriptionSpec
from src.strategies.scanner_strategy import HighDemandLowSupplyScannerStrategy


def test_generic_scanner_strategy_defaults():
    strategy = HighDemandLowSupplyScannerStrategy(name="Scanner")

    spec = strategy.scanner_spec
    assert isinstance(spec, ScannerSubscriptionSpec)
    assert spec.instrument == "STK"
    assert spec.location_code == "STK.US.MAJOR"
    assert spec.scan_code == "TOP_PERC_GAIN"
    assert spec.number_of_rows == 50
    assert "floatSharesBelow" not in spec.filters

    profile_payload = strategy.scanner_profile_payload()
    assert profile_payload["numberOfRows"] == 50
    assert profile_payload["instrument"] == "STK"
    assert profile_payload["filters"]["volumeAbove"] == 500_000
    assert profile_payload["filters"]["priceBelow"] == 10.0

    assert strategy.scanner_tag_filters["volumeAbove"] == 500_000

    filter_map = {entry["name"]: entry for entry in strategy.describe_scanner_filters()}
    assert filter_map["volumeAbove"]["value"] == 500_000
    assert filter_map["priceBelow"]["value"] == 10.0

    summary = list(strategy.summary_points)
    assert summary

    updated_profile = {
        "instrument": "STK",
        "locationCode": "STK.US.MAJOR",
        "scanCode": "TOP_PERC_GAIN",
        "numberOfRows": 25,
        "filters": {"volumeAbove": 1_000_000},
    }
    strategy.apply_scanner_profile(updated_profile)

    refreshed_spec = strategy.scanner_spec
    assert refreshed_spec.number_of_rows == 25
    assert refreshed_spec.filters["volumeAbove"] == 1_000_000
    assert strategy.scanner_tag_filters["volumeAbove"] == 1_000_000

    refreshed_filters = {
        entry["name"]: entry for entry in strategy.describe_scanner_filters()
    }
    assert refreshed_filters["volumeAbove"]["value"] == 1_000_000
    assert strategy.scanner_profile_payload()["numberOfRows"] == 25


def test_registry_applies_scanner_profile_and_schedule():
    registry = StrategyRegistry()
    registry.register(
        HighDemandLowSupplyScannerStrategy,
        identifier="scanner_high_demand_low_supply",
    )

    profile = {
        "instrument": "STK",
        "locationCode": "STK.US",
        "scanCode": "HOT_BY_VOLUME",
        "numberOfRows": 10,
        "filters": {
            "priceAbove": 2.5,
            "volumeAbove": 2_000_000,
            "floatSharesBelow": 5_000_000,
        },
    }
    schedule = {
        "frequency": "weekly",
        "time_of_day": "15:30:00",
        "timezone": "Europe/London",
        "weekdays": [1, 4],
        "offset_seconds": 120,
    }

    config = StrategyConfigModel(
        strategy_type="scanner_high_demand_low_supply",
        title="Configured Scanner",
        enabled=True,
        scanner_profile=profile,
        scanner_schedule=schedule,
    )

    strategy = registry.create_instance(config)

    spec = strategy.scanner_spec
    assert isinstance(spec, ScannerSubscriptionSpec)
    assert spec.scan_code == "HOT_BY_VOLUME"
    assert spec.number_of_rows == 10
    assert "floatSharesBelow" not in spec.filters
    assert spec.filters["priceAbove"] == 2.5
    assert spec.filters["volumeAbove"] == 2_000_000
    assert strategy.scanner_tag_filters["priceAbove"] == 2.5

    schedule_model = strategy.schedule
    assert schedule_model.frequency == "weekly"
    assert schedule_model.timezone == "Europe/London"
    assert set(schedule_model.weekdays or ()) == {1, 4}
    assert strategy.scanner_schedule["offset_seconds"] == 120

    payload = strategy.scanner_profile_payload()
    assert payload["numberOfRows"] == 10
    assert payload["scanCode"] == "HOT_BY_VOLUME"

    filter_map = {entry["name"]: entry for entry in strategy.describe_scanner_filters()}
    assert filter_map["priceAbove"]["value"] == 2.5
    assert filter_map["volumeAbove"]["value"] == 2_000_000
