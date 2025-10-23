#!/usr/bin/env python3
"""Dataset quality validation for the trend probability pipeline."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, MutableMapping, Sequence

import numpy as np


Numeric = (int, float)


@dataclass
class FieldStatistics:
    """Aggregated statistics for a numeric field."""

    mean: float | None
    variance: float | None
    missing_ratio: float
    count: int


def _load_dataset(path: Path) -> list[MutableMapping[str, object]]:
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


def _discover_splits(base_path: Path) -> list[str]:
    if base_path.is_file():
        if base_path.suffix != ".json":
            raise ValueError(f"unsupported dataset file format: {base_path}")
        return [base_path.stem]

    splits: list[str] = []
    for candidate in sorted(base_path.glob("*.json")):
        splits.append(candidate.stem)
    return splits


def _resolve_split_path(base_path: Path, split: str) -> Path:
    if base_path.is_file():
        return base_path
    return base_path / f"{split}.json"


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

    if args.splits:
        splits = list(args.splits)
    else:
        baseline_splits = set(_discover_splits(baseline_path))
        candidate_splits = set(_discover_splits(candidate_path))
        splits = sorted(baseline_splits & candidate_splits)
        if not splits:
            parser.error("no matching dataset splits found between baseline and candidate paths")

    overall_failures: list[str] = []

    for split in splits:
        baseline_file = _resolve_split_path(baseline_path, split)
        candidate_file = _resolve_split_path(candidate_path, split)

        if not baseline_file.exists():
            overall_failures.append(f"split '{split}' missing baseline file at {baseline_file}")
            continue
        if not candidate_file.exists():
            overall_failures.append(f"split '{split}' missing candidate file at {candidate_file}")
            continue

        baseline_records = _load_dataset(baseline_file)
        candidate_records = _load_dataset(candidate_file)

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

        print(f"Split '{split}':")
        print("  Baseline statistics:")
        print(_format_statistics(baseline_stats))
        print("  Candidate statistics:")
        print(_format_statistics(candidate_stats))

        if failures:
            print("  Result: FAIL")
            for issue in failures:
                print(f"    - {issue}")
        else:
            print("  Result: PASS (all monitored metrics within thresholds)")

        overall_failures.extend(f"split '{split}': {issue}" for issue in failures)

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

    if overall_failures:
        print("\nValidation failed:")
        for message in overall_failures:
            print(f"  - {message}")
        return 1

    print("\nValidation completed successfully.")
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised via CLI
    sys.exit(main())
