#!/usr/bin/env python3
"""Dataset quality validation for the trend probability pipeline."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Mapping, MutableMapping, Sequence

import pyarrow.parquet as pq

import numpy as np


Numeric = (int, float)


@dataclass
class FieldStatistics:
    """Aggregated statistics for a numeric field."""

    mean: float | None
    variance: float | None
    missing_ratio: float
    count: int


def _load_table_dataset(path: Path) -> list[MutableMapping[str, object]]:
    if path.suffix == ".json":
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)

        if not isinstance(data, list):
            raise ValueError(f"dataset file {path} must contain a JSON array")

        records: list[MutableMapping[str, object]] = []
        for idx, item in enumerate(data):
            if not isinstance(item, Mapping):
                raise ValueError(f"record {idx} in {path} is not a JSON object")
            records.append(dict(item))
        return records

    if path.suffix == ".parquet":
        table = pq.read_table(path)
        return [dict(row) for row in table.to_pylist()]

    raise ValueError(f"unsupported table dataset format: {path}")


def _load_npz_tensor(path: Path) -> tuple[np.ndarray, Mapping[str, object]]:
    archive = np.load(path, allow_pickle=True)
    try:
        tensor_key = None
        for candidate in ("tensor", "observations"):
            if candidate in archive:
                tensor_key = candidate
                break
        if tensor_key is None:
            if not archive.files:
                tensor = np.zeros((0,), dtype=float)
            else:
                tensor = archive[archive.files[0]]
        else:
            tensor = archive[tensor_key]

        metadata: dict[str, object] = {}
        for key in archive.files:
            if key == tensor_key:
                continue
            value = archive[key]
            if isinstance(value, np.ndarray) and value.shape == ():
                metadata[key] = value.item()
            elif isinstance(value, np.ndarray):
                metadata[key] = value.tolist()
            else:
                metadata[key] = value
        return np.asarray(tensor), metadata
    finally:
        archive.close()


_MODE_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "table": (".json", ".parquet"),
    "patch": (".npz",),
    "lob": (".npz",),
}


def _split_name_from_path(path: Path) -> str:
    stem = path.stem
    return stem.split("_")[0]


def _discover_splits(base_path: Path, mode: str) -> list[str]:
    allowed_exts = _MODE_EXTENSIONS[mode]
    if base_path.is_file():
        if base_path.suffix not in allowed_exts:
            raise ValueError(f"unsupported dataset file format: {base_path}")
        return [_split_name_from_path(base_path)]

    splits: set[str] = set()
    for ext in allowed_exts:
        for candidate in sorted(base_path.glob(f"*{ext}")):
            splits.add(_split_name_from_path(candidate))
    return sorted(splits)


def _resolve_split_path(base_path: Path, split: str, mode: str) -> Path:
    if base_path.is_file():
        return base_path

    allowed_exts = _MODE_EXTENSIONS[mode]
    for ext in allowed_exts:
        candidate = base_path / f"{split}{ext}"
        if candidate.exists():
            return candidate

    for ext in allowed_exts:
        matches = sorted(base_path.glob(f"{split}_*{ext}"))
        if matches:
            return matches[0]

    raise FileNotFoundError(f"no dataset file found for split '{split}' in {base_path}")


def _is_numeric(value: object) -> bool:
    return isinstance(value, Numeric) and not isinstance(value, bool)


def compute_field_statistics(records: Sequence[Mapping[str, object]]) -> dict[str, FieldStatistics]:
    """Compute numeric summaries for a dataset split."""

    if not records:
        return {}

    numeric_fields: set[str] = set()
    for record in records:
        for key, value in record.items():
            if value is None:
                continue
            if _is_numeric(value):
                numeric_fields.add(key)

    summaries: dict[str, FieldStatistics] = {}
    total_records = len(records)

    for field in sorted(numeric_fields):
        values: list[float] = []
        missing = 0
        for record in records:
            value = record.get(field)
            if value is None:
                missing += 1
                continue
            if _is_numeric(value):
                values.append(float(value))
            else:
                missing += 1

        if values:
            arr = np.asarray(values, dtype=float)
            mean = float(np.mean(arr))
            variance = float(np.var(arr))
        else:
            mean = None
            variance = None

        summaries[field] = FieldStatistics(
            mean=mean,
            variance=variance,
            missing_ratio=(missing / total_records) if total_records else 0.0,
            count=len(values),
        )

    return summaries


def compute_tensor_statistics(tensor: np.ndarray) -> FieldStatistics:
    if tensor.size == 0:
        return FieldStatistics(mean=None, variance=None, missing_ratio=0.0, count=0)

    mean = float(np.mean(tensor))
    variance = float(np.var(tensor))
    return FieldStatistics(mean=mean, variance=variance, missing_ratio=0.0, count=int(tensor.size))


def compare_statistics(
    baseline: Mapping[str, FieldStatistics],
    candidate: Mapping[str, FieldStatistics],
    *,
    relative_threshold: float,
    absolute_threshold: float,
    missing_threshold: float,
) -> list[str]:
    """Compare statistics between baseline and candidate datasets."""

    failures: list[str] = []
    baseline_fields = set(baseline.keys())
    candidate_fields = set(candidate.keys())

    missing_fields = baseline_fields - candidate_fields
    extra_fields = candidate_fields - baseline_fields

    for field in sorted(missing_fields):
        failures.append(f"field '{field}' missing in candidate dataset")
    for field in sorted(extra_fields):
        failures.append(f"unexpected field '{field}' present only in candidate dataset")

    for field in sorted(baseline_fields & candidate_fields):
        base_stats = baseline[field]
        cand_stats = candidate[field]

        for metric_name in ("mean", "variance"):
            base_value = getattr(base_stats, metric_name)
            cand_value = getattr(cand_stats, metric_name)
            if base_value is None or cand_value is None:
                continue

            diff = abs(base_value - cand_value)
            denominator = abs(base_value)
            if denominator > absolute_threshold:
                relative = diff / denominator
            else:
                relative = diff

            if relative > relative_threshold:
                failures.append(
                    (
                        f"field '{field}' {metric_name} difference {diff:.6f} "
                        f"(baseline={base_value:.6f}, candidate={cand_value:.6f}, rel={relative:.6f}) "
                        f"exceeds threshold {relative_threshold:.6f}"
                    )
                )

        missing_diff = abs(base_stats.missing_ratio - cand_stats.missing_ratio)
        if missing_diff > missing_threshold:
            failures.append(
                (
                    f"field '{field}' missing ratio difference {missing_diff:.6f} "
                    f"(baseline={base_stats.missing_ratio:.6f}, candidate={cand_stats.missing_ratio:.6f}) "
                    f"exceeds threshold {missing_threshold:.6f}"
                )
            )

    return failures


def validate_news_features(records: Sequence[Mapping[str, object]]) -> list[str]:
    """Perform placeholder checks for news feature alignment."""

    issues: list[str] = []
    for index, record in enumerate(records):
        if "news_sentiment" not in record:
            issues.append(f"record {index} missing 'news_sentiment' field")
        else:
            value = record["news_sentiment"]
            if value is not None and not _is_numeric(value):
                issues.append(f"record {index} has non-numeric news_sentiment value: {value!r}")

        if "news_signal" not in record:
            issues.append(f"record {index} missing 'news_signal' field")
        else:
            value = record["news_signal"]
            if value is not None and not isinstance(value, str):
                issues.append(f"record {index} has non-string news_signal value: {value!r}")

    return issues


def validate_patch_tensor(tensor: np.ndarray, metadata: Mapping[str, object]) -> list[str]:
    issues: list[str] = []
    if tensor.ndim != 3:
        issues.append(f"patch tensor expected 3 dimensions but received shape {tensor.shape}")
        return issues

    patch_length = metadata.get("patch_length")
    if patch_length is not None and tensor.shape[1] != int(patch_length):
        issues.append(
            f"patch length mismatch: tensor length {tensor.shape[1]} vs metadata {patch_length}"
        )

    feature_names = metadata.get("feature_names")
    if isinstance(feature_names, (list, tuple)) and tensor.shape[2] != len(feature_names):
        issues.append(
            f"feature dimension mismatch: tensor features {tensor.shape[2]} vs metadata {len(feature_names)}"
        )
    return issues


def validate_lob_tensor(tensor: np.ndarray, metadata: Mapping[str, object]) -> list[str]:
    issues: list[str] = []
    if tensor.ndim != 3:
        issues.append(f"LOB tensor expected 3 dimensions but received shape {tensor.shape}")
        return issues

    depth_levels = metadata.get("depth_levels")
    if depth_levels is not None and tensor.shape[1] != int(depth_levels):
        issues.append(
            f"depth level mismatch: tensor depth {tensor.shape[1]} vs metadata {depth_levels}"
        )

    if tensor.shape[2] < 4:
        issues.append(
            f"LOB tensor requires at least four channels (bid price/size, ask price/size); received {tensor.shape[2]}"
        )

    time_steps = metadata.get("time_steps")
    if time_steps is not None and tensor.shape[0] != int(time_steps):
        issues.append(
            f"time step mismatch: tensor steps {tensor.shape[0]} vs metadata {time_steps}"
        )
    return issues


def _format_statistics(stats: Mapping[str, FieldStatistics]) -> str:
    if not stats:
        return "    (no numeric fields detected)"

    lines = []
    for field in sorted(stats.keys()):
        value = stats[field]
        mean_repr = "None" if value.mean is None else f"{value.mean:.6f}"
        variance_repr = "None" if value.variance is None else f"{value.variance:.6f}"
        lines.append(
            (
                f"    {field}: mean={mean_repr} variance={variance_repr} "
                f"missing_ratio={value.missing_ratio:.6f} count={value.count}"
            )
        )
    return "\n".join(lines)


def _format_tensor_statistics(stat: FieldStatistics, shape: Sequence[int]) -> str:
    mean_repr = "None" if stat.mean is None else f"{stat.mean:.6f}"
    variance_repr = "None" if stat.variance is None else f"{stat.variance:.6f}"
    return (
        f"    tensor: mean={mean_repr} variance={variance_repr} "
        f"count={stat.count} shape={tuple(shape)}"
    )


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Validate trend dataset artifacts by comparing numerical summaries between "
            "a baseline dataset and a candidate dataset."
        )
    )
    parser.add_argument("--baseline", required=True, help="Path to the baseline dataset directory or JSON file.")
    parser.add_argument("--candidate", required=True, help="Path to the candidate dataset directory or JSON file.")
    parser.add_argument(
        "--interval",
        default="1m",
        help="Dataset interval label used for reporting (default: 1m).",
    )
    parser.add_argument(
        "--mode",
        choices=sorted(_MODE_EXTENSIONS.keys()),
        default="table",
        help="Dataset representation mode to validate (default: table).",
    )
    parser.add_argument(
        "--splits",
        nargs="*",
        help="Optional list of dataset split names to validate (defaults to intersection of available splits).",
    )
    parser.add_argument(
        "--relative-threshold",
        type=float,
        default=0.05,
        help="Maximum allowed relative difference for numeric metrics (default: 0.05).",
    )
    parser.add_argument(
        "--absolute-threshold",
        type=float,
        default=1e-6,
        help=(
            "Absolute difference tolerance applied when the baseline metric is close to zero "
            "to avoid unstable relative comparisons (default: 1e-6)."
        ),
    )
    parser.add_argument(
        "--missing-threshold",
        type=float,
        default=0.02,
        help="Maximum allowed difference in missing value ratios (default: 0.02).",
    )
    parser.add_argument(
        "--report-path",
        default="validation_report.json",
        help="File path where a JSON validation summary will be written (default: validation_report.json).",
    )
    parser.add_argument(
        "--enforce-news-alignment",
        action="store_true",
        help=(
            "Enable strict validation for news feature placeholders. When set the command fails "
            "if the candidate dataset contains malformed news sentiment fields."
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_argument_parser()
    args = parser.parse_args(argv)

    baseline_path = Path(args.baseline)
    candidate_path = Path(args.candidate)

    if not baseline_path.exists():
        parser.error(f"baseline path not found: {baseline_path}")
    if not candidate_path.exists():
        parser.error(f"candidate path not found: {candidate_path}")

    mode = args.mode.lower()

    if args.splits:
        splits = list(args.splits)
    else:
        baseline_splits = set(_discover_splits(baseline_path, mode))
        candidate_splits = set(_discover_splits(candidate_path, mode))
        splits = sorted(baseline_splits & candidate_splits)
        if not splits:
            parser.error("no matching dataset splits found between baseline and candidate paths")

    overall_failures: list[str] = []
    report_splits: dict[str, object] = {}
    report: dict[str, object] = {
        "interval": args.interval,
        "mode": mode,
        "splits": report_splits,
    }

    for split in splits:
        baseline_file = _resolve_split_path(baseline_path, split, mode)
        candidate_file = _resolve_split_path(candidate_path, split, mode)

        split_report: dict[str, object] = {
            "baseline_path": str(baseline_file),
            "candidate_path": str(candidate_file),
        }

        if not baseline_file.exists():
            message = f"split '{split}' missing baseline file at {baseline_file}"
            overall_failures.append(message)
            split_report["status"] = "fail"
            split_report["failures"] = [message]
            report_splits[split] = split_report
            continue
        if not candidate_file.exists():
            message = f"split '{split}' missing candidate file at {candidate_file}"
            overall_failures.append(message)
            split_report["status"] = "fail"
            split_report["failures"] = [message]
            report_splits[split] = split_report
            continue

        print(f"Split '{split}':")

        if mode == "table":
            baseline_records = _load_table_dataset(baseline_file)
            candidate_records = _load_table_dataset(candidate_file)

            baseline_stats = compute_field_statistics(baseline_records)
            candidate_stats = compute_field_statistics(candidate_records)

            failures = compare_statistics(
                baseline_stats,
                candidate_stats,
                relative_threshold=args.relative_threshold,
                absolute_threshold=args.absolute_threshold,
                missing_threshold=args.missing_threshold,
            )

            news_issues = validate_news_features(candidate_records)
            if args.enforce_news_alignment and news_issues:
                failures.extend(f"news feature issue: {issue}" for issue in news_issues)

            print("  Baseline statistics:")
            print(_format_statistics(baseline_stats))
            print("  Candidate statistics:")
            print(_format_statistics(candidate_stats))

            split_report["baseline_statistics"] = {
                field: asdict(stat) for field, stat in baseline_stats.items()
            }
            split_report["candidate_statistics"] = {
                field: asdict(stat) for field, stat in candidate_stats.items()
            }
            split_report["news_issues"] = news_issues

            if args.enforce_news_alignment:
                if news_issues:
                    print("  News feature validation issues detected (see failure details above).")
                else:
                    print("  News feature placeholders validated successfully.")
            elif news_issues:
                print("  News feature advisory findings:")
                for issue in news_issues:
                    print(f"    - {issue}")
            else:
                print("  Note: news feature alignment checks are running in advisory mode.")

        else:
            baseline_tensor, baseline_meta = _load_npz_tensor(baseline_file)
            candidate_tensor, candidate_meta = _load_npz_tensor(candidate_file)

            baseline_stats = {"tensor": compute_tensor_statistics(baseline_tensor)}
            candidate_stats = {"tensor": compute_tensor_statistics(candidate_tensor)}

            failures = compare_statistics(
                baseline_stats,
                candidate_stats,
                relative_threshold=args.relative_threshold,
                absolute_threshold=args.absolute_threshold,
                missing_threshold=0.0,
            )

            if baseline_tensor.shape != candidate_tensor.shape:
                failures.append(
                    "tensor shape mismatch: "
                    f"baseline {baseline_tensor.shape} vs candidate {candidate_tensor.shape}"
                )

            validator = validate_patch_tensor if mode == "patch" else validate_lob_tensor
            for label, tensor, metadata in (
                ("baseline", baseline_tensor, baseline_meta),
                ("candidate", candidate_tensor, candidate_meta),
            ):
                for issue in validator(tensor, metadata):
                    failures.append(f"{label} tensor issue: {issue}")

            print("  Baseline tensor statistics:")
            print(_format_tensor_statistics(baseline_stats["tensor"], baseline_tensor.shape))
            print("  Candidate tensor statistics:")
            print(_format_tensor_statistics(candidate_stats["tensor"], candidate_tensor.shape))

            split_report["baseline_shape"] = list(map(int, baseline_tensor.shape))
            split_report["candidate_shape"] = list(map(int, candidate_tensor.shape))
            split_report["baseline_metadata"] = baseline_meta
            split_report["candidate_metadata"] = candidate_meta
            split_report["baseline_statistics"] = {
                "tensor": asdict(baseline_stats["tensor"])
            }
            split_report["candidate_statistics"] = {
                "tensor": asdict(candidate_stats["tensor"])
            }

        if failures:
            print("  Result: FAIL")
            for issue in failures:
                print(f"    - {issue}")
        else:
            print("  Result: PASS (all monitored metrics within thresholds)")

        split_report["failures"] = failures
        split_report["status"] = "fail" if failures else "pass"
        report_splits[split] = split_report

        overall_failures.extend(f"split '{split}': {issue}" for issue in failures)

    report["status"] = "fail" if overall_failures else "pass"

    report_path = Path(args.report_path)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    with report_path.open("w", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)

    print(f"\nValidation report written to {report_path}")

    if overall_failures:
        print("Validation failed:")
        for message in overall_failures:
            print(f"  - {message}")
        return 1

    print("Validation completed successfully.")
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised via CLI
    sys.exit(main())
