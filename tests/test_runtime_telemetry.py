from datetime import datetime, timedelta, timezone

from src.strategy.runtime import DomRuntimeTelemetryService


def test_snapshot_timestamps_are_normalised_to_utc():
    service = DomRuntimeTelemetryService()
    service.start_session("demo-strategy")

    local_timestamp = datetime(2024, 5, 1, 12, 0, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))

    service.record_dom_snapshot("demo-strategy", timestamp=local_timestamp)
    service.log_event("demo-strategy", "hello", timestamp=local_timestamp)

    snapshot = service.snapshot("demo-strategy")

    expected_iso = local_timestamp.astimezone(timezone.utc).isoformat()
    assert snapshot["data_push"]["last_data_timestamp"] == expected_iso
    assert snapshot["data_push"]["last_data_timestamp"].endswith("+00:00")

    hello_log = next(entry for entry in snapshot["logs"] if entry["message"] == "hello")
    assert hello_log["timestamp"] == expected_iso
    assert hello_log["timestamp"].endswith("+00:00")


def test_snapshot_timestamps_normalise_naive_local_to_utc():
    service = DomRuntimeTelemetryService()
    service.start_session("demo-strategy-naive")

    naive_local = datetime(2024, 5, 1, 12, 0, 0)  # 无 tzinfo
    service.record_dom_snapshot("demo-strategy-naive", timestamp=naive_local)
    service.log_event("demo-strategy-naive", "naive", timestamp=naive_local)

    snapshot = service.snapshot("demo-strategy-naive")
    local_tz = datetime.now().astimezone().tzinfo or timezone.utc
    expected_iso = naive_local.replace(tzinfo=local_tz).astimezone(timezone.utc).isoformat()

    assert snapshot["data_push"]["last_data_timestamp"] == expected_iso
    assert snapshot["data_push"]["last_data_timestamp"].endswith("+00:00")

    entry = next(entry for entry in snapshot["logs"] if entry["message"] == "naive")
    assert entry["timestamp"] == expected_iso
    assert entry["timestamp"].endswith("+00:00")
