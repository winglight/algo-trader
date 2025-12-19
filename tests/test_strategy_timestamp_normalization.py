import importlib
from datetime import datetime, timezone

import pytest


@pytest.fixture(autouse=True)
def _reset_timezone_cache(monkeypatch):
    import src.server.routes.strategy as strategy

    strategy._LOCAL_TIMEZONE = None
    monkeypatch.delenv("SERVER_TIMEZONE", raising=False)
    monkeypatch.delenv("TZ", raising=False)
    yield
    strategy._LOCAL_TIMEZONE = None


def _get_module(monkeypatch, tz_name: str | None = None):
    import src.server.routes.strategy as strategy

    strategy._LOCAL_TIMEZONE = None
    monkeypatch.delenv("SERVER_TIMEZONE", raising=False)
    monkeypatch.delenv("TZ", raising=False)
    if tz_name:
        monkeypatch.setenv("SERVER_TIMEZONE", tz_name)
    importlib.reload(strategy)
    return strategy


def _assert_utc_iso(timestamp: str, expected: str):
    assert timestamp == expected
    parsed = datetime.fromisoformat(timestamp)
    assert parsed.tzinfo == timezone.utc


def test_timestamp_or_none_naive_string_defaults_to_config_timezone(monkeypatch):
    strategy = _get_module(monkeypatch, "Asia/Shanghai")

    result = strategy._timestamp_or_none("2024-05-01T12:00:00")

    _assert_utc_iso(result, "2024-05-01T04:00:00+00:00")


def test_timestamp_or_none_respects_explicit_offset(monkeypatch):
    strategy = _get_module(monkeypatch, "Asia/Shanghai")

    result = strategy._timestamp_or_none("2024-05-01T12:00:00+02:00")

    _assert_utc_iso(result, "2024-05-01T10:00:00+00:00")


def test_timestamp_or_none_accepts_utc_string(monkeypatch):
    strategy = _get_module(monkeypatch, "Asia/Shanghai")

    result = strategy._timestamp_or_none("2024-05-01T12:00:00Z")

    _assert_utc_iso(result, "2024-05-01T12:00:00+00:00")


def test_timestamp_or_none_accepts_numeric_timestamp(monkeypatch):
    strategy = _get_module(monkeypatch, "Asia/Shanghai")

    result = strategy._timestamp_or_none(1714555200)

    _assert_utc_iso(result, "2024-05-01T09:20:00+00:00")


def test_append_helpers_normalize_timestamps(monkeypatch):
    strategy = _get_module(monkeypatch, "Asia/Shanghai")

    signals: list[dict] = []
    strategy._append_signal_entry(signals, {"timestamp": "2024-05-01T12:00:00", "side": "BUY"})
    assert len(signals) == 1
    _assert_utc_iso(signals[0]["timestamp"], "2024-05-01T04:00:00+00:00")

    processing: list[dict] = []
    strategy._append_processing_entry(
        processing,
        {"timestamp": "2024-05-01T12:00:00", "metric": 1.0, "threshold": 2.0},
    )
    assert len(processing) == 1
    _assert_utc_iso(processing[0]["timestamp"], "2024-05-01T04:00:00+00:00")


def test_strategy_telemetry_response_timestamps_are_normalized(monkeypatch):
    strategy = _get_module(monkeypatch, "Asia/Shanghai")

    signals = strategy._map_signal_entries(
        [{"timestamp": "2024-05-01T12:00:00", "side": "BUY"}]
    )
    processing = strategy._map_processing_log(
        [{"timestamp": "2024-05-01T12:00:00", "metric": 1.0, "threshold": 2.0}]
    )
    refreshed_at = strategy._timestamp_or_none("2024-05-01T12:00:00")

    response = strategy.StrategyTelemetryResponse(
        strategy_id="demo",
        refreshed_at=refreshed_at,
        subscriptions=[],
        signals=signals,
        processing_log=processing,
    )

    _assert_utc_iso(response.refreshed_at, "2024-05-01T04:00:00+00:00")
    _assert_utc_iso(response.signals[0].timestamp, "2024-05-01T04:00:00+00:00")
    _assert_utc_iso(response.processing_log[0].timestamp, "2024-05-01T04:00:00+00:00")
