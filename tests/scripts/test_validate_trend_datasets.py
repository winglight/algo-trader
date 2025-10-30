from pathlib import Path

import json
import numpy as np

from scripts import validate_trend_datasets


def _write_json_split(base_dir: Path, split: str, records: list[dict[str, object]]) -> Path:
    base_dir.mkdir(parents=True, exist_ok=True)
    path = base_dir / f"{split}.json"
    with path.open("w", encoding="utf-8") as fh:
        json.dump(records, fh, ensure_ascii=False, indent=2)
    return path


def _write_npz_split(base_dir: Path, split: str, tensor: np.ndarray, **metadata: object) -> Path:
    base_dir.mkdir(parents=True, exist_ok=True)
    path = base_dir / f"{split}.npz"
    np.savez_compressed(path, tensor=tensor, **metadata)
    return path


def test_validate_table_mode_generates_report(tmp_path: Path) -> None:
    baseline_dir = tmp_path / "baseline"
    candidate_dir = tmp_path / "candidate"
    records = [
        {"timestamp": 1, "open": 100.0, "high": 101.0, "low": 99.5, "close": 100.5, "volume": 10.0},
        {"timestamp": 2, "open": 100.5, "high": 101.5, "low": 100.0, "close": 101.0, "volume": 12.0},
    ]
    _write_json_split(baseline_dir, "train", records)
    _write_json_split(candidate_dir, "train", records)

    report_path = tmp_path / "report.json"
    exit_code = validate_trend_datasets.main(
        [
            "--baseline",
            str(baseline_dir),
            "--candidate",
            str(candidate_dir),
            "--splits",
            "train",
            "--mode",
            "table",
            "--report-path",
            str(report_path),
        ]
    )

    assert exit_code == 0
    with report_path.open("r", encoding="utf-8") as fh:
        report = json.load(fh)
    assert report["status"] == "pass"
    assert "train" in report["splits"]


def test_validate_patch_mode_checks_tensor(tmp_path: Path) -> None:
    baseline_dir = tmp_path / "baseline_patch"
    candidate_dir = tmp_path / "candidate_patch"
    tensor = np.ones((2, 3, 2), dtype=np.float32)
    _write_npz_split(baseline_dir, "train", tensor=tensor, patch_length=3, feature_names=np.array(["open", "close"]))
    _write_npz_split(candidate_dir, "train", tensor=tensor, patch_length=3, feature_names=np.array(["open", "close"]))

    report_path = tmp_path / "patch_report.json"
    exit_code = validate_trend_datasets.main(
        [
            "--baseline",
            str(baseline_dir),
            "--candidate",
            str(candidate_dir),
            "--splits",
            "train",
            "--mode",
            "patch",
            "--report-path",
            str(report_path),
        ]
    )

    assert exit_code == 0
    with report_path.open("r", encoding="utf-8") as fh:
        payload = json.load(fh)
    assert payload["status"] == "pass"
    assert payload["splits"]["train"]["status"] == "pass"


def test_validate_lob_mode_detects_shape_mismatch(tmp_path: Path) -> None:
    baseline_dir = tmp_path / "baseline_lob"
    candidate_dir = tmp_path / "candidate_lob"
    baseline_tensor = np.ones((2, 2, 4), dtype=np.float32)
    candidate_tensor = np.ones((3, 2, 4), dtype=np.float32)
    _write_npz_split(baseline_dir, "train", tensor=baseline_tensor, depth_levels=2, time_steps=2)
    _write_npz_split(candidate_dir, "train", tensor=candidate_tensor, depth_levels=2, time_steps=3)

    report_path = tmp_path / "lob_report.json"
    exit_code = validate_trend_datasets.main(
        [
            "--baseline",
            str(baseline_dir),
            "--candidate",
            str(candidate_dir),
            "--splits",
            "train",
            "--mode",
            "lob",
            "--report-path",
            str(report_path),
        ]
    )

    assert exit_code == 1
    with report_path.open("r", encoding="utf-8") as fh:
        payload = json.load(fh)
    assert payload["status"] == "fail"
    assert payload["splits"]["train"]["status"] == "fail"
    assert any("shape mismatch" in msg for msg in payload["splits"]["train"]["failures"])
