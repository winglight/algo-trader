from __future__ import annotations

import argparse
import asyncio
import json
import pickle
from datetime import datetime
from pathlib import Path

from src.common.market_data.aggregation import aggregate_records, resolve_interval_spec
from src.market_data.storage import LocalDataIndexer, _read_filtered_records


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Load local bars for backtest replay.")
    parser.add_argument("--data-root", required=True)
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--source-interval", required=True)
    parser.add_argument("--target-interval", required=True)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--output-dir", required=True)
    return parser.parse_args()


def _aggregate_bars(records: list[dict[str, object]], *, interval: str, symbol: str) -> list[dict[str, object]]:
    try:
        spec = resolve_interval_spec(interval)
    except ValueError:
        return records
    aggregated = aggregate_records(
        records,
        symbol=symbol,
        interval=spec.duration,
        timestamp_getter=lambda record: record.get("timestamp"),
    )
    for bucket in aggregated:
        bucket["interval"] = interval
    return aggregated


async def _run(args: argparse.Namespace) -> None:
    indexer = LocalDataIndexer(args.data_root)
    start = datetime.fromisoformat(args.start)
    end = datetime.fromisoformat(args.end)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    data_type = f"bar_{args.source_interval}"
    entries = await indexer.get_ranges(args.symbol, data_type, refresh=False)
    filtered = [
        entry
        for entry in entries
        if not ((start and entry.end and entry.end < start) or (end and entry.start and entry.start > end))
    ]
    results: list[dict[str, object]] = []
    manifest: list[dict[str, object]] = []
    total = len(filtered)
    for index, entry in enumerate(filtered, start=1):
        batch = _read_filtered_records(entry.path, start, end)
        if args.source_interval != args.target_interval:
            batch = _aggregate_bars(
                [item for item in batch if isinstance(item, dict)],
                interval=args.target_interval,
                symbol=args.symbol,
            )
        results.extend(item for item in batch if isinstance(item, dict))
        chunk_path = output_dir / f"chunk_{index:04d}.pkl"
        with chunk_path.open("wb") as handle:
            pickle.dump([item for item in batch if isinstance(item, dict)], handle, protocol=pickle.HIGHEST_PROTOCOL)
        manifest.append(
            {
                "chunk_path": str(chunk_path),
                "count": len(batch),
                "file_index": index,
                "file_total": total,
                "path": str(entry.path),
            }
        )
        print(
            json.dumps(
                {
                    "event": "chunk",
                    "file_index": index,
                    "file_total": total,
                    "path": str(entry.path),
                    "records": len(batch),
                    "aggregated_records": len(results),
                    "chunk_path": str(chunk_path),
                },
                ensure_ascii=True,
            ),
            flush=True,
        )
    with (output_dir / "manifest.json").open("w", encoding="utf-8") as handle:
        json.dump(manifest, handle, ensure_ascii=True)


def main() -> None:
    args = _parse_args()
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
