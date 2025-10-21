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
    svc.start_session(101, subscription_id="sub-1", symbol="ES")
    return svc


def test_snapshot_initial_state(
    service: DomRuntimeTelemetryService, clock: ManualClock
) -> None:
    snapshot = service.snapshot(101)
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
    assert snapshot["data_push"]["status_cause"] == "Awaiting first DOM snapshot"
    assert snapshot["data_push"]["status_cause_code"] == "awaiting_data"
    assert snapshot["data_push"]["status_cause_at"] == clock.now().isoformat()
    assert snapshot["stop_levels"] == {
        "stop_loss_enabled": False,
        "stop_loss_price": None,
        "take_profit_enabled": False,
        "take_profit_price": None,
    }


def test_record_dom_snapshot_and_counts(
    service: DomRuntimeTelemetryService, clock: ManualClock
) -> None:
    service.record_dom_snapshot(101)
    service.record_threshold_hit(101)
    service.record_signal(101, "buy")
    service.record_signal(101, "SELL")
    clock.tick(1)
    snapshot = service.snapshot(101)
    assert snapshot["summary"]["is_receiving_data"] is True
    assert snapshot["summary"]["awaiting_data"] is False
    assert snapshot["summary"]["processed_count"] == 1
    assert snapshot["summary"]["threshold_hits"] == 1
    assert snapshot["summary"]["buy_signals"] == 1
    assert snapshot["summary"]["sell_signals"] == 1
    assert snapshot["data_push"]["last_data_timestamp"].endswith("+00:00")
    assert snapshot["data_push"]["status_cause"] is None
    assert snapshot["data_push"]["status_cause_code"] is None
    assert snapshot["data_push"]["status_cause_at"] is None


def test_signal_side_validation(service: DomRuntimeTelemetryService) -> None:
    with pytest.raises(ValueError):
        service.record_signal(101, "hold")


def test_stale_detection(service: DomRuntimeTelemetryService, clock: ManualClock) -> None:
    service.record_dom_snapshot(101)
    clock.tick(4)
    snapshot = service.snapshot(101)
    assert snapshot["summary"]["is_receiving_data"] is False
    assert snapshot["summary"]["awaiting_data"] is True
    assert snapshot["data_push"]["status_reason"] == "No DOM data received for 4.0 seconds"
    assert snapshot["data_push"]["status_cause"] == "No DOM data received for 4.0 seconds"
    assert snapshot["data_push"]["status_cause_code"] == "stale_data"
    assert snapshot["data_push"]["status_cause_at"] == clock.now().isoformat()
    logs = snapshot["logs"]
    assert any(entry["message"].startswith("No DOM data received") for entry in logs)


def test_stale_detection_logs_only_once(
    service: DomRuntimeTelemetryService, clock: ManualClock
) -> None:
    service.record_dom_snapshot(101)
    clock.tick(4)
    first_snapshot = service.snapshot(101)
    initial_count = sum(
        1 for entry in first_snapshot["logs"] if entry["message"].startswith("No DOM data received")
    )
    assert initial_count == 1

    # Subsequent snapshots without new data should not duplicate the warning.
    clock.tick(1)
    second_snapshot = service.snapshot(101)
    repeat_count = sum(
        1 for entry in second_snapshot["logs"] if entry["message"].startswith("No DOM data received")
    )
    assert repeat_count == 1


def test_warning_resets_after_new_data(
    service: DomRuntimeTelemetryService, clock: ManualClock
) -> None:
    service.record_dom_snapshot(101)
    clock.tick(4)
    service.snapshot(101)

    service.record_dom_snapshot(101)
    recovery_snapshot = service.snapshot(101)
    assert recovery_snapshot["data_push"]["status_cause"] is None
    assert recovery_snapshot["data_push"]["status_cause_code"] is None
    assert recovery_snapshot["data_push"]["status_cause_at"] is None
    clock.tick(4)
    snapshot = service.snapshot(101)
    warning_messages = [
        entry["message"]
        for entry in snapshot["logs"]
        if entry["message"].startswith("No DOM data received")
    ]
    assert len(warning_messages) == 2
    assert warning_messages[0] == warning_messages[1]


def test_default_log_limit(clock: ManualClock) -> None:
    service = DomRuntimeTelemetryService(clock=clock.now, stale_after=timedelta(seconds=3))
    service.start_session(202)
    for idx in range(25):
        clock.tick(0.1)
        service.log_event(202, f"log-{idx}")
    logs = service.snapshot(202)["logs"]
    assert len(logs) == 20
    assert logs[0]["message"] == "log-5"


def test_log_truncation(service: DomRuntimeTelemetryService, clock: ManualClock) -> None:
    for idx in range(10):
        clock.tick(0.1)
        service.log_event(101, f"event-{idx}")
    snapshot = service.snapshot(101)
    logs = snapshot["logs"]
    assert len(logs) == 5
    assert logs[0]["message"] == "event-5"
    assert logs[-1]["message"] == "event-9"


def test_record_stop_levels(service: DomRuntimeTelemetryService) -> None:
    service.record_stop_levels(
        101,
        stop_loss_enabled=True,
        stop_loss_price=10.5,
        take_profit_enabled=True,
        take_profit_price=15.25,
    )
    snapshot = service.snapshot(101)
    assert snapshot["stop_levels"] == {
        "stop_loss_enabled": True,
        "stop_loss_price": 10.5,
        "take_profit_enabled": True,
        "take_profit_price": 15.25,
    }
