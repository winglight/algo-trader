from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from scripts.convert_task_results_to_legacy import (
    ConversionConfig,
    DEFAULT_FIELD_MAPPING,
    _load_input,
    _normalise_record,
    main,
)


def _sample_payload() -> dict[str, object]:
    return {
        "taskId": "task-001",
        "legacy_job_id": "legacy-001",
        "state": "completed",
        "timestamps": {
            "queued_at": "2024-06-14T00:00:00+00:00",
            "started": "2024-06-14T00:01:00+00:00",
            "finished": "2024-06-14T00:05:30+00:00",
        },
        "payload": {
            "summary": {"sharpe": 1.42},
            "bestParameters": {"lookback": 10},
            "metrics": {"return": 0.12},
            "samples": 24,
        },
        "metadata": {"requested_by": "qa"},
    }


def test_normalise_record_uses_default_mapping() -> None:
    config = ConversionConfig(field_mapping=DEFAULT_FIELD_MAPPING)
    record = _normalise_record(_sample_payload(), config=config)

    assert record["task_id"] == "task-001"
    assert record["job_id"] == "legacy-001"
    assert record["status"] == "completed"
    assert record["result_summary"] == {"sharpe": 1.42}
    assert record["best_parameters"] == {"lookback": 10}
    assert record["metrics"] == {"return": 0.12}
    assert record["samples"] == 24
    assert record["metadata"] == {"requested_by": "qa"}

    expected_duration = (
        datetime.fromisoformat("2024-06-14T00:05:30+00:00")
        - datetime.fromisoformat("2024-06-14T00:01:00+00:00")
    ).total_seconds()
    assert record["duration_seconds"] == expected_duration


def test_normalise_record_handles_missing_optional_fields() -> None:
    payload = {
        "id": "task-002",
        "status": "queued",
    }
    config = ConversionConfig(field_mapping=DEFAULT_FIELD_MAPPING)
    record = _normalise_record(payload, config=config)

    assert record["task_id"] == "task-002"
    assert record["job_id"] is None
    assert record["status"] == "queued"
    assert record["result_summary"] == {}
    assert record["best_parameters"] == {}
    assert record["metrics"] == {}
    assert "duration_seconds" not in record


def test_load_input_accepts_single_object(tmp_path: Path) -> None:
    input_path = tmp_path / "payload.json"
    input_path.write_text(json.dumps(_sample_payload()), encoding="utf-8")

    items = list(_load_input(str(input_path)))
    assert len(items) == 1
    assert items[0]["taskId"] == "task-001"


def test_main_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    input_path = tmp_path / "input.json"
    output_path = tmp_path / "output.json"
    input_path.write_text(json.dumps([_sample_payload()]), encoding="utf-8")

    exit_code = main(
        ["--input", str(input_path), "--output", str(output_path)]
    )
    assert exit_code == 0

    data = json.loads(output_path.read_text(encoding="utf-8"))
    assert isinstance(data, list)
    assert data[0]["task_id"] == "task-001"
    assert data[0]["job_id"] == "legacy-001"
    assert data[0]["raw_payload"]["taskId"] == "task-001"

