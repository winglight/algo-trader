from datetime import datetime, timedelta, timezone

from src.strategy.runtime import DomRuntimeTelemetryService


def test_candle_telemetry_uses_receipt_time_for_staleness() -> None:
    current = datetime(2026, 5, 6, 12, 0, 0, tzinfo=timezone.utc)

    def clock() -> datetime:
        return current

    service = DomRuntimeTelemetryService(clock=clock, stale_after=timedelta(minutes=5))
    service.start_session("demo")

    candle_end = datetime(2026, 5, 6, 11, 55, 0, tzinfo=timezone.utc)
    service.record_data_event("demo", timestamp=candle_end, symbol="MES", data_label="bar")

    snapshot = service.snapshot("demo")
    assert snapshot["summary"]["is_receiving_data"] is True
    assert snapshot["summary"]["awaiting_data"] is False
    assert snapshot["data_push"]["last_data_timestamp"] == candle_end.isoformat()
    assert snapshot["data_push"]["last_event_timestamp"] == current.isoformat()

    current = current + timedelta(minutes=4, seconds=59)
    snapshot = service.snapshot("demo")
    assert snapshot["summary"]["is_receiving_data"] is True

    current = current + timedelta(seconds=2)
    snapshot = service.snapshot("demo")
    assert snapshot["summary"]["is_receiving_data"] is False
    assert snapshot["summary"]["awaiting_data"] is True
