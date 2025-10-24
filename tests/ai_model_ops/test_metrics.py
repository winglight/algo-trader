"""Tests for the AI Model Ops Prometheus metrics helpers."""

from __future__ import annotations

import re

import pytest

from src.ai_model_ops.metrics import collect_metrics, record_job_run, reset_metrics


@pytest.fixture(autouse=True)
def _reset_metrics() -> None:
    """Ensure each test runs with a clean registry."""

    reset_metrics()


def _parse_metric(metrics_payload: bytes, metric_name: str) -> str:
    pattern = re.compile(rf"^{re.escape(metric_name)}.*$", re.MULTILINE)
    match = pattern.search(metrics_payload.decode())
    assert match is not None, f"Metric {metric_name} not found in payload"
    return match.group(0)


def test_record_job_run_success_records_duration() -> None:
    with record_job_run("training"):
        pass

    metric_line = _parse_metric(
        collect_metrics(), "ai_model_ops_job_duration_seconds_count{job_type=\"training\"}"
    )
    assert metric_line.endswith(" 1"), metric_line


def test_record_job_run_failure_increments_counter() -> None:
    with pytest.raises(RuntimeError):
        with record_job_run("training"):
            raise RuntimeError("boom")

    metric_line = _parse_metric(
        collect_metrics(), "ai_model_ops_job_failures_total{job_type=\"training\"}"
    )
    assert metric_line.endswith(" 1"), metric_line
