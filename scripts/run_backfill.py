#!/usr/bin/env python3
"""
Run a market-data backfill job locally without starting the FastAPI server.

This script enqueues a backfill job via BackfillManager and executes it
immediately using the existing MarketDataServiceClient and
HistoricalDataProvider implementations. Progress events are printed to the
console so you can observe the lifecycle without relying on the websocket
hub or Redis forwarding.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

import sys
from pathlib import Path

# Ensure project root is on sys.path so `src.*` imports work when running directly
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from src.server.market_data import (
    BackfillManager,
    MarketDataCatalog,
    MarketDataServiceClient,
)
from src.market_data.storage import HistoricalDataProvider


class ConsoleHub:
    """Simple hub that prints backfill progress events to stdout."""

    async def broadcast(self, channel: str, payload: dict[str, Any]) -> None:
        progress = payload.get("progress") or {}
        status = progress.get("status") or "update"
        message = progress.get("message") or ""
        job = payload.get("job") or {}
        timestamp = datetime.now(timezone.utc).isoformat()
        print(f"[{timestamp}] {job.get('id', channel)} {status.upper()}: {message}")


def parse_timestamp(raw: str) -> datetime:
    """Parse ISO-8601 timestamps (with optional trailing Z)."""

    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def run_backfill(args: argparse.Namespace, start: datetime, end: datetime) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    catalog = MarketDataCatalog(base_path=args.output_dir)
    provider = HistoricalDataProvider(base_path=args.output_dir)
    hub = ConsoleHub()
    manager = BackfillManager(catalog=catalog, websocket_hub=hub)
    client = MarketDataServiceClient(args.service_url, timeout=args.timeout)

    job = await manager.enqueue_backfill(
        args.symbol,
        args.timeframe,
        start=start,
        end=end,
    )
    print(f"Enqueued job {job.id}")

    try:
        job = await manager.run_backfill_job_with_service(
            job.id,
            client=client,
            storage=provider,
        )
    finally:
        await client.aclose()

    print(f"Job {job.id} finished with status: {job.status}")
    if job.metadata:
        print("Result metadata:")
        for key, value in job.metadata.items():
            print(f"  {key}: {value}")
    if job.logs:
        print("Job logs:")
        for entry in job.logs:
            print(f"  - {entry}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a market-data backfill locally.")
    parser.add_argument("--service-url", required=True, help="Market data service base URL.")
    parser.add_argument("--symbol", required=True, help="Instrument symbol (e.g. ES).")
    parser.add_argument("--timeframe", default="bar_1m", help="Data type / timeframe.")
    parser.add_argument("--start", required=True, help="Inclusive start (ISO 8601, e.g. 2024-01-01T00:00:00Z).")
    parser.add_argument("--end", required=True, help="Inclusive end (ISO 8601).")
    parser.add_argument(
        "--output-dir",
        default="data/market-data",
        help="Directory where cached parquet files will be written.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=20.0,
        help="HTTP timeout in seconds when calling the market data service.",
    )
    args = parser.parse_args()

    start = parse_timestamp(args.start)
    end = parse_timestamp(args.end)
    if end <= start:
        parser.error("--end must be greater than --start")

    asyncio.run(run_backfill(args, start, end))


if __name__ == "__main__":
    main()
