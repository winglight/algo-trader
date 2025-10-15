from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.strategy.runtime import DomRuntimeTelemetryService


class ManualClock:
    def __init__(self, start: datetime) -> None:
        self._current = start

    def now(self) -> datetime:
        return self._current

    def tick(self, seconds: float) -> None:
        self._current = self._current + timedelta(seconds=seconds)


@pytest.fixture()
def clock() -> ManualClock:
    return ManualClock(datetime(2024, 1, 1, tzinfo=timezone.utc))


@pytest.fixture()
def service(clock: ManualClock) -> DomRuntimeTelemetryService:
    svc = DomRuntimeTelemetryService(clock=clock.now, stale_after=timedelta(seconds=3), max_logs=5)
    svc.start_session("alpha", subscription_id="sub-1", symbol="ES")
    return svc


def test_snapshot_initial_state(service: DomRuntimeTelemetryService) -> None:
    snapshot = service.snapshot("alpha")
    assert snapshot["summary"] == {
        "is_receiving_data": False,
        "awaiting_data": True,
        "runtime_seconds": 0.0,
        "processed_count": 0,
        "threshold_hits": 0,
        "buy_signals": 0,
        "sell_signals": 0,
    }
    assert snapshot["data_push"]["last_data_timestamp"] is None
    assert snapshot["data_push"]["status_reason"] == "Awaiting first DOM snapshot"
    assert snapshot["stop_levels"] == {
        "stop_loss_enabled": False,
        "stop_loss_price": None,
        "take_profit_enabled": False,
        "take_profit_price": None,
    }


def test_record_dom_snapshot_and_counts(
    service: DomRuntimeTelemetryService, clock: ManualClock
) -> None:
    service.record_dom_snapshot("alpha")
    service.record_threshold_hit("alpha")
    service.record_signal("alpha", "buy")
    service.record_signal("alpha", "SELL")
    clock.tick(1)
    snapshot = service.snapshot("alpha")
    assert snapshot["summary"]["is_receiving_data"] is True
    assert snapshot["summary"]["awaiting_data"] is False
    assert snapshot["summary"]["processed_count"] == 1
    assert snapshot["summary"]["threshold_hits"] == 1
    assert snapshot["summary"]["buy_signals"] == 1
    assert snapshot["summary"]["sell_signals"] == 1
    assert snapshot["data_push"]["last_data_timestamp"].endswith("+00:00")


def test_signal_side_validation(service: DomRuntimeTelemetryService) -> None:
    with pytest.raises(ValueError):
        service.record_signal("alpha", "hold")


def test_stale_detection(service: DomRuntimeTelemetryService, clock: ManualClock) -> None:
    service.record_dom_snapshot("alpha")
    clock.tick(4)
    snapshot = service.snapshot("alpha")
    assert snapshot["summary"]["is_receiving_data"] is False
    assert snapshot["summary"]["awaiting_data"] is True
    assert "No DOM data received" in snapshot["data_push"]["status_reason"]
    logs = snapshot["logs"]
    assert any(entry["message"].startswith("No DOM data received") for entry in logs)


def test_stale_detection_logs_only_once(
    service: DomRuntimeTelemetryService, clock: ManualClock
) -> None:
    service.record_dom_snapshot("alpha")
    clock.tick(4)
    first_snapshot = service.snapshot("alpha")
    initial_count = sum(
        1 for entry in first_snapshot["logs"] if entry["message"].startswith("No DOM data received")
    )
    assert initial_count == 1

    # Subsequent snapshots without new data should not duplicate the warning.
    clock.tick(1)
    second_snapshot = service.snapshot("alpha")
    repeat_count = sum(
        1 for entry in second_snapshot["logs"] if entry["message"].startswith("No DOM data received")
    )
    assert repeat_count == 1


def test_warning_resets_after_new_data(
    service: DomRuntimeTelemetryService, clock: ManualClock
) -> None:
    service.record_dom_snapshot("alpha")
    clock.tick(4)
    service.snapshot("alpha")

    service.record_dom_snapshot("alpha")
    clock.tick(4)
    snapshot = service.snapshot("alpha")
    warning_messages = [
        entry["message"]
        for entry in snapshot["logs"]
        if entry["message"].startswith("No DOM data received")
    ]
    assert len(warning_messages) == 2
    assert warning_messages[0] == warning_messages[1]


def test_default_log_limit(clock: ManualClock) -> None:
    service = DomRuntimeTelemetryService(clock=clock.now, stale_after=timedelta(seconds=3))
    service.start_session("bravo")
    for idx in range(25):
        clock.tick(0.1)
        service.log_event("bravo", f"log-{idx}")
    logs = service.snapshot("bravo")["logs"]
    assert len(logs) == 20
    assert logs[0]["message"] == "log-5"


def test_log_truncation(service: DomRuntimeTelemetryService, clock: ManualClock) -> None:
    for idx in range(10):
        clock.tick(0.1)
        service.log_event("alpha", f"event-{idx}")
    snapshot = service.snapshot("alpha")
    logs = snapshot["logs"]
    assert len(logs) == 5
    assert logs[0]["message"] == "event-5"
    assert logs[-1]["message"] == "event-9"


def test_record_stop_levels(service: DomRuntimeTelemetryService) -> None:
    service.record_stop_levels(
        "alpha",
        stop_loss_enabled=True,
        stop_loss_price=10.5,
        take_profit_enabled=True,
        take_profit_price=15.25,
    )
    snapshot = service.snapshot("alpha")
    assert snapshot["stop_levels"] == {
        "stop_loss_enabled": True,
        "stop_loss_price": 10.5,
        "take_profit_enabled": True,
        "take_profit_price": 15.25,
    }

