#!/usr/bin/env python3
"""Create staging-ready optimizer datasets and environment configuration."""

from __future__ import annotations

import argparse
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Mapping

import pyarrow as pa
import pyarrow.parquet as pq

ROOT_DIR = Path(__file__).resolve().parents[2]
CONFIG_DIR = ROOT_DIR / "config"
DATA_DIR = ROOT_DIR / "data"
EXAMPLE_ENV = CONFIG_DIR / "optimizer_service.env.example"


@dataclass(slots=True)
class DatasetConfig:
    """Configuration for the synthetic DOM dataset."""

    symbol: str
    start: datetime
    points: int
    frequency_seconds: int
    base_price: float
    amplitude: float
    trend: float
    exchange: str = "CME"
    currency: str = "USD"
    subscription_id: str = "staging-dom"


def _format_env_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    return f'"{text}"'


def _load_template_lines(path: Path) -> list[str]:
    if not path.exists():
        raise FileNotFoundError(
            f"Optimizer service example env file not found: {path!s}."
        )
    return path.read_text(encoding="utf-8").splitlines()


def _write_env_file(
    template_lines: list[str],
    overrides: Mapping[str, object],
    *,
    output_path: Path,
) -> None:
    remaining = {key: _format_env_value(value) for key, value in overrides.items()}
    rendered: list[str] = []
    for line in template_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            rendered.append(line)
            continue
        key, _, _ = line.partition("=")
        key = key.strip()
        if key in remaining:
            rendered.append(f"{key}={remaining.pop(key)}")
        else:
            rendered.append(line)
    for key in sorted(remaining):
        rendered.append(f"{key}={remaining[key]}")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(rendered) + "\n", encoding="utf-8")


def _generate_dom_dataset(config: DatasetConfig, *, root: Path, overwrite: bool) -> Path:
    if config.points <= 0:
        raise ValueError("dataset points must be positive")
    if config.frequency_seconds <= 0:
        raise ValueError("frequency must be positive")

    timestamp = config.start
    rows = []
    for index in range(config.points):
        price = (
            config.base_price
            + config.trend * index
            + config.amplitude * math.sin(index / 25.0)
        )
        timestamp = config.start + timedelta(seconds=config.frequency_seconds * index)
        rows.append(
            {
                "subscription_id": f"{config.subscription_id}-{config.symbol}",
                "symbol": config.symbol,
                "exchange": config.exchange,
                "currency": config.currency,
                "timestamp": timestamp,
                "mid_price": price,
                "best_bid_price": price - 0.25,
                "best_ask_price": price + 0.25,
                "date": timestamp.date().isoformat(),
            }
        )

    dom_root = root / config.symbol / config.start.strftime("%Y/%m/%d")
    dom_root.mkdir(parents=True, exist_ok=True)
    target = dom_root / "staging-dom.parquet"
    if target.exists() and not overwrite:
        raise FileExistsError(
            f"Dataset already exists at {target!s}; pass --overwrite to replace it."
        )

    table = pa.table({key: [row[key] for row in rows] for key in rows[0]})
    pq.write_table(table, target)
    return target


def _apply_env_overrides(env_path: Path, overrides: Mapping[str, object]) -> None:
    template_lines = _load_template_lines(EXAMPLE_ENV)
    _write_env_file(template_lines, overrides, output_path=env_path)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate staging DOM data and optimizer environment overrides.",
    )
    parser.add_argument(
        "--symbol",
        default="ES-STAGING",
        help="Symbol for the synthetic DOM dataset (default: ES-STAGING)",
    )
    parser.add_argument(
        "--start",
        default="2024-05-20T09:00:00",
        help="ISO timestamp for the first snapshot (default: 2024-05-20T09:00:00)",
    )
    parser.add_argument(
        "--points",
        type=int,
        default=7200,
        help="Number of DOM snapshots to generate (default: 7200)",
    )
    parser.add_argument(
        "--frequency-seconds",
        type=int,
        default=1,
        help="Interval between snapshots in seconds (default: 1)",
    )
    parser.add_argument(
        "--base-price",
        type=float,
        default=4200.0,
        help="Baseline price used to synthesise DOM levels (default: 4200.0)",
    )
    parser.add_argument(
        "--trend",
        type=float,
        default=0.001,
        help="Linear trend applied to the synthetic prices (default: 0.001)",
    )
    parser.add_argument(
        "--amplitude",
        type=float,
        default=0.8,
        help="Amplitude for the sinusoidal component (default: 0.8)",
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        default=DATA_DIR / "market-data" / "dom",
        help="Directory where the DOM dataset will be written",
    )
    parser.add_argument(
        "--env-path",
        type=Path,
        default=CONFIG_DIR / "optimizer_service.staging.env",
        help="Path for the generated staging environment file",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing dataset and environment files",
    )
    parser.add_argument(
        "--backend",
        default="thread",
        help="Optimizer execution backend for staging (default: thread)",
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=6,
        help="Maximum workers for the execution backend (default: 6)",
    )
    parser.add_argument(
        "--worker-concurrency",
        type=int,
        default=2,
        help="Optimizer worker concurrency for staging (default: 2)",
    )
    parser.add_argument(
        "--vector-target-mb",
        type=float,
        default=768.0,
        help="Target memory budget per vector batch in MiB (default: 768)",
    )
    parser.add_argument(
        "--vector-max",
        type=int,
        default=96,
        help="Maximum parameter combinations per vector batch (default: 96)",
    )
    parser.add_argument(
        "--topk-limit",
        type=int,
        default=40,
        help="Top-N summary limit for staging (default: 40)",
    )
    parser.add_argument(
        "--chunk-threshold",
        type=int,
        default=256,
        help="Combination threshold that triggers chunking (default: 256)",
    )
    parser.add_argument(
        "--chunk-size",
        type=int,
        default=128,
        help="Maximum combinations per chunk (default: 128)",
    )
    parser.add_argument(
        "--progress-channel",
        default="optimizer.progress.staging",
        help="Redis channel for progress updates (default: optimizer.progress.staging)",
    )
    parser.add_argument(
        "--result-channel",
        default="optimizer.result.staging",
        help="Redis channel for job results (default: optimizer.result.staging)",
    )
    return parser.parse_args()


def main() -> None:
    args = _parse_args()

    start = datetime.fromisoformat(args.start)
    dataset_cfg = DatasetConfig(
        symbol=args.symbol,
        start=start,
        points=args.points,
        frequency_seconds=args.frequency_seconds,
        base_price=args.base_price,
        amplitude=args.amplitude,
        trend=args.trend,
    )

    dataset_path = _generate_dom_dataset(
        dataset_cfg,
        root=args.output_root,
        overwrite=args.overwrite,
    )

    env_overrides = {
        "OPTIMIZER_PROGRESS_CHANNEL": args.progress_channel,
        "OPTIMIZER_RESULT_CHANNEL": args.result_channel,
        "OPTIMIZER_EXECUTION_BACKEND": args.backend,
        "OPTIMIZER_EXECUTION_MAX_WORKERS": args.max_workers,
        "OPTIMIZER_WORKER_CONCURRENCY": args.worker_concurrency,
        "OPTIMIZER_VECTOR_BATCH_TARGET_MEMORY_MB": args.vector_target_mb,
        "OPTIMIZER_VECTOR_BATCH_MAX_COMBINATIONS": args.vector_max,
        "OPTIMIZER_TOPK_SUMMARY_LIMIT": args.topk_limit,
        "OPTIMIZER_CHUNK_COMBINATION_THRESHOLD": args.chunk_threshold,
        "OPTIMIZER_CHUNK_MAX_COMBINATIONS": args.chunk_size,
        "OPTIMIZER_MARKET_DATA_ROOT": str(args.output_root.parents[2] / "market-data"),
        "OPTIMIZER_MARKET_DATA_DOM_SUBDIR": args.output_root.name,
    }

    if args.env_path.exists() and not args.overwrite:
        raise FileExistsError(
            f"Environment file already exists at {args.env_path!s}; pass --overwrite to replace it."
        )

    _apply_env_overrides(args.env_path, env_overrides)

    print(f"[staging] DOM dataset written to {dataset_path}")
    print(f"[staging] Optimizer environment file generated at {args.env_path}")


if __name__ == "__main__":  # pragma: no cover - script entry point
    main()
