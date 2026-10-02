#!/usr/bin/env python
"""Compact legacy bar parquet files into monthly files with de-duplication."""

from __future__ import annotations

import argparse
import asyncio
import logging
from collections import defaultdict
from datetime import datetime, timezone
import os
from pathlib import Path
import re
from typing import Iterable
import sys

try:
    import pyarrow.parquet as pq  # type: ignore
except Exception as exc:  # pragma: no cover - runtime guard
    raise SystemExit("pyarrow is required to run this script") from exc

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from ati_shared_sdk.common.market_data.storage import HistoricalDataProvider


def _normalize_timeframe_arg(value: str) -> str:
    text = value.strip()
    if not text:
        raise ValueError("timeframe must not be empty")
    return text if text.startswith("bar_") else f"bar_{text}"


def _month_key(ts: datetime) -> str:
    utc = ts.astimezone(timezone.utc)
    return f"{utc.year:04d}{utc.month:02d}"


def _iter_parquet_files(base_path: Path, timeframe: str) -> Iterable[Path]:
    root = base_path / timeframe
    if not root.exists():
        return []
    return root.rglob("*.parquet")


def _read_records(path: Path) -> list[dict[str, object]]:
    table = pq.read_table(path)
    records = table.to_pylist()
    cleaned: list[dict[str, object]] = []
    for record in records:
        timestamp = record.get("timestamp")
        if timestamp is None:
            continue
        if isinstance(timestamp, str):
            try:
                timestamp = datetime.fromisoformat(timestamp)
            except ValueError:
                continue
        record["timestamp"] = timestamp.astimezone(timezone.utc)
        cleaned.append(record)
    return cleaned


async def _compact(
    base_path: Path,
    timeframe: str,
    *,
    symbol_filter: str | None = None,
    dry_run: bool = False,
    cleanup_empty_dirs: bool = True,
) -> None:
    provider = HistoricalDataProvider(base_path=base_path)
    buckets: dict[tuple[str, str], list[dict[str, object]]] = defaultdict(list)
    legacy_files: dict[str, set[Path]] = defaultdict(set)
    monthly_pattern = re.compile(r"^\d{6}_.+_.+$")

    for file_path in _iter_parquet_files(base_path, timeframe):
        symbol = file_path.parent.name
        if symbol_filter and symbol_filter != symbol:
            continue
        if not monthly_pattern.match(file_path.stem):
            legacy_files[symbol].add(file_path)
        records = _read_records(file_path)
        for record in records:
            timestamp = record.get("timestamp")
            if not isinstance(timestamp, datetime):
                continue
            buckets[(symbol, _month_key(timestamp))].append(record)

    if not buckets:
        logging.info("No records found for compaction.")
        return

    for (symbol, month), records in buckets.items():
        logging.info(
            "Compacting %s %s records=%s", symbol, month, len(records)
        )
        if dry_run:
            continue
        await provider.cache_bars(
            symbol,
            records,
            timeframe=timeframe,
        )

    if dry_run:
        return

    for symbol, paths in legacy_files.items():
        if not paths:
            continue
        logging.info("Removing %s legacy files for %s", len(paths), symbol)
        for path in paths:
            try:
                path.unlink()
            except OSError as exc:
                logging.warning("Failed to delete %s: %s", path, exc)

    if cleanup_empty_dirs:
        root = base_path / timeframe
        if root.exists():
            for dirpath, dirnames, filenames in os.walk(root, topdown=False):
                if filenames:
                    continue
                try:
                    Path(dirpath).rmdir()
                except OSError:
                    continue


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Compact bar parquet files into monthly de-duplicated files."
    )
    parser.add_argument(
        "--base-path",
        default="data/market-data",
        help="Root market data directory.",
    )
    parser.add_argument(
        "--timeframe",
        required=True,
        help="Timeframe like 1m/5m or bar_1m.",
    )
    parser.add_argument(
        "--symbol",
        help="Optional symbol to compact (default: all symbols).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Scan and report without writing.",
    )
    parser.add_argument(
        "--keep-empty-dirs",
        action="store_true",
        help="Do not remove empty directories after compaction.",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    timeframe = _normalize_timeframe_arg(args.timeframe)
    base_path = Path(args.base_path)
    asyncio.run(
        _compact(
            base_path,
            timeframe,
            symbol_filter=args.symbol,
            dry_run=args.dry_run,
            cleanup_empty_dirs=not args.keep_empty_dirs,
        )
    )


if __name__ == "__main__":
    main()
