from datetime import UTC, datetime

import pytest

from src.market_data.builtin_indicators import BuiltInIndicatorEngine, ema_points, rsi_points
from src.market_data.dom_metrics import DOMAnalyticsProcessor, cme_session_id


def _bars(values: list[float]) -> list[dict]:
    return [
        {"timestamp": datetime(2026, 9, 12, 12, index, tzinfo=UTC).isoformat(), "close": value}
        for index, value in enumerate(values)
    ]


def test_ema3_is_calculated_on_the_backend() -> None:
    points = ema_points(_bars([1, 2, 3]), 3)
    assert [point["value"] for point in points] == pytest.approx([1, 1.5, 2.25])


def test_wilder_rsi14_warms_up_and_reaches_100_for_rising_closes() -> None:
    points = rsi_points(_bars([float(value) for value in range(1, 17)]), 14)
    assert all(point["value"] is None for point in points[:14])
    assert points[14]["value"] == 100.0
    assert points[15]["value"] == 100.0


def test_dom_cvd_uses_ofi_and_resets_at_cme_session_boundary() -> None:
    processor = DOMAnalyticsProcessor(depth_levels=1)
    first = processor.update({
        "timestamp": "2026-09-12T20:00:00Z",
        "bids": [{"price": 100, "size": 10}],
        "asks": [{"price": 101, "size": 10}],
    })
    second = processor.update({
        "timestamp": "2026-09-12T20:00:01Z",
        "bids": [{"price": 100, "size": 12}],
        "asks": [{"price": 101, "size": 9}],
    })
    next_session = processor.update({
        "timestamp": "2026-09-12T22:00:00Z",
        "bids": [{"price": 100, "size": 12}],
        "asks": [{"price": 101, "size": 9}],
    })
    assert first["ofi"] == 0
    assert second["ofi"] == 3
    assert second["cvd"] == 3
    assert next_session["cvd"] == 0
    assert first["session_id"] != next_session["session_id"]


def test_cme_session_id_uses_chicago_dst_timezone() -> None:
    assert cme_session_id("2026-07-01T21:59:59Z") == "2026-07-01"
    assert cme_session_id("2026-07-01T22:00:00Z") == "2026-07-02"


def test_engine_buckets_dom_cvd_to_chart_timeframe() -> None:
    engine = BuiltInIndicatorEngine()
    engine.update_bars("MNQU6", "bar_5m", _bars([1, 2, 3]))
    snapshots = engine.update_cvd("MNQU6", "2026-09-12T12:07:30Z", 42)
    cvd = next(series for series in snapshots[0]["series"] if series["id"] == "cvd")
    assert cvd["points"] == [{"time": 1789214700, "value": 42.0}]
