"""Integration tests for the dataset validation utility."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path


def _write_dataset(path: Path, records: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        json.dump(records, fh)


def _run_validator(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[bytes]:
    repo_root = Path(__file__).resolve().parents[2]
    script = repo_root / "scripts" / "validate_trend_datasets.py"
    command = [sys.executable, str(script), *args]
    return subprocess.run(command, cwd=cwd or repo_root, check=False, capture_output=True)


def test_validation_script_reports_pass(tmp_path: Path) -> None:
    baseline_dir = tmp_path / "baseline"
    candidate_dir = tmp_path / "candidate"

    baseline_records = [
        {"open": 100.0, "high": 110.0, "low": 95.0, "close": 105.0, "volume": 50, "return_rate": 0.0, "news_sentiment": 0.0, "news_signal": None},
        {"open": 105.0, "high": 115.0, "low": 100.0, "close": 108.0, "volume": 60, "return_rate": 0.0285714, "news_sentiment": 0.0, "news_signal": None},
    ]
    candidate_records = [dict(record) for record in baseline_records]

    _write_dataset(baseline_dir / "train.json", baseline_records)
    _write_dataset(candidate_dir / "train.json", candidate_records)

    result = _run_validator("--baseline", str(baseline_dir), "--candidate", str(candidate_dir), "--splits", "train")

    assert result.returncode == 0
    assert b"Result: PASS" in result.stdout
    assert b"Validation completed successfully" in result.stdout


def test_validation_script_reports_failure(tmp_path: Path) -> None:
    baseline_dir = tmp_path / "baseline"
    candidate_dir = tmp_path / "candidate"

    baseline_records = [
        {"open": 100.0, "high": 110.0, "low": 95.0, "close": 105.0, "volume": 50, "return_rate": 0.0, "news_sentiment": 0.0, "news_signal": None},
        {"open": 105.0, "high": 115.0, "low": 100.0, "close": 108.0, "volume": 60, "return_rate": 0.0285714, "news_sentiment": 0.0, "news_signal": None},
    ]
    candidate_records = [
        {"open": 110.0, "high": 120.0, "low": 105.0, "close": 115.0, "volume": 50, "return_rate": 0.0, "news_sentiment": 0.0, "news_signal": None},
        {"open": 115.0, "high": 125.0, "low": 110.0, "close": 118.0, "volume": 60, "return_rate": 0.0260869, "news_sentiment": 0.0, "news_signal": None},
    ]

    _write_dataset(baseline_dir / "train.json", baseline_records)
    _write_dataset(candidate_dir / "train.json", candidate_records)

    result = _run_validator("--baseline", str(baseline_dir), "--candidate", str(candidate_dir), "--splits", "train")

    assert result.returncode == 1
    assert b"Result: FAIL" in result.stdout
    assert b"Validation failed" in result.stdout
