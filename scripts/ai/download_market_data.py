#!/usr/bin/env python3
"""Download historical candles and cache them locally for AI Model Ops."""

from __future__ import annotations

import argparse
import asyncio
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Mapping, Sequence

from src.ai.trend_probability.data.dataset_manager import DatasetManager, DatasetSplit
from src.ai_model_ops.dataset_cache import (
    build_windowed_cache_id,
    extract_feature_names,
    infer_time_bounds,
    normalise_timestamp,
    write_split_metadata,
)
from ati_shared_sdk.common.market_data.storage import HistoricalBar, HistoricalDataProvider, LocalDataIndexer
from src.server.market_data import MarketDataBarPayload, MarketDataServiceClient


@dataclass(frozen=True)
class DownloadConfig:
    base_url: str
    symbol: str
    timeframe: str
    start: datetime
    end: datetime
    cache_path: Path
    artifact_path: Path
    market_data_path: Path
    split: DatasetSplit
    lookback: int | None = None
    store_parquet: bool = True


def _parse_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


async def _fetch_bars(
    client: MarketDataServiceClient,
    *,
    symbol: str,
    timeframe: str,
    start: datetime,
    end: datetime,
) -> list[Mapping[str, object]]:
    response = await client.fetch_historical(
        symbol=symbol,
        timeframe=timeframe,
        start=start,
        end=end,
    )
    records: list[Mapping[str, object]] = []
    for entry in response.items:
        if not isinstance(entry, MarketDataBarPayload):
            continue
        ts = entry.timestamp.astimezone(UTC).timestamp() if entry.timestamp else None
        records.append(
            {
                "symbol": symbol,
                "interval": timeframe,
                "open": entry.open,
                "high": entry.high,
                "low": entry.low,
                "close": entry.close,
                "volume": entry.volume or 0.0,
                "timestamp": int(ts) if ts is not None else None,
            }
        )
    return records


def _to_historical_bars(
    symbol: str, records: Sequence[Mapping[str, object]]
) -> list[HistoricalBar]:
    bars: list[HistoricalBar] = []
    for entry in records:
        ts = normalise_timestamp(entry.get("timestamp"))
        if ts is None:
            continue
        bars.append(
            HistoricalBar(
                timestamp=ts,
                open=float(entry.get("open", 0.0)),
                high=float(entry.get("high", 0.0)),
                low=float(entry.get("low", 0.0)),
                close=float(entry.get("close", 0.0)),
                volume=float(entry.get("volume", 0.0)),
            )
        )
    return bars


async def _store_parquet(
    provider: HistoricalDataProvider,
    symbol: str,
    timeframe: str,
    records: Sequence[Mapping[str, object]],
) -> Path | None:
    bars = _to_historical_bars(symbol, records)
    if not bars:
        return None
    return await provider.cache_bars(symbol, bars, timeframe=timeframe)


def _prepare_dataset_cache(
    manager: DatasetManager,
    records: Sequence[Mapping[str, object]],
    *,
    symbol: str,
    interval: str,
    split: DatasetSplit,
    lookback: int | None,
) -> Path:
    limited = list(records)
    if lookback is not None:
        limited = limited[-lookback:]
    manager.prepare_split(limited, split, symbol=symbol, interval=interval)
    dataset = manager.get_split(split)
    rows = len(dataset)
    feature_names = extract_feature_names(dataset)
    start_at, end_at = infer_time_bounds(dataset)
    cache_id = build_windowed_cache_id(
        symbol,
        interval,
        split.value,
        start_at=start_at,
        end_at=end_at,
    )
    cache_path = manager.cache_split(split, cache_id=cache_id)
    write_split_metadata(
        cache_path,
        symbol=symbol,
        interval=interval,
        split=split.value,
        lookback=lookback or rows,
        rows=rows,
        feature_count=len(feature_names),
        created_at=datetime.now(UTC),
        start_at=start_at,
        end_at=end_at,
        features=feature_names,
        synthetic=False,
        id=cache_id,
    )
    return cache_path


async def _run(config: DownloadConfig) -> None:
    client = MarketDataServiceClient(config.base_url)
    try:
        records = await _fetch_bars(
            client,
            symbol=config.symbol,
            timeframe=config.timeframe,
            start=config.start,
            end=config.end,
        )
    finally:
        await client.aclose()

    if config.lookback:
        records = records[-config.lookback :]

    if not records:
        raise RuntimeError("No records returned for the requested range")

    if config.store_parquet:
        indexer = LocalDataIndexer(config.market_data_path)
        provider = HistoricalDataProvider(config.market_data_path, indexer=indexer)
        await _store_parquet(provider, config.symbol, config.timeframe, records)

    manager = DatasetManager(
        cache_path=config.cache_path,
        artifact_base_path=config.artifact_path,
        default_symbol=config.symbol,
        default_interval=config.timeframe,
        sequence_length=256,
    )
    _prepare_dataset_cache(
        manager,
        records,
        symbol=config.symbol,
        interval=config.timeframe,
        split=config.split,
        lookback=config.lookback,
    )


def _parse_args(argv: Sequence[str] | None = None) -> DownloadConfig:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", required=True, help="Symbol to download, e.g. BTC-USDT.")
    parser.add_argument("--interval", required=True, help="Timeframe identifier, e.g. 1h.")
    parser.add_argument("--start", required=True, help="Start timestamp (ISO 8601).")
    parser.add_argument("--end", required=True, help="End timestamp (ISO 8601).")
    parser.add_argument(
        "--base-url",
        default=os.getenv("MARKET_DATA_SERVICE_URL") or "http://localhost:8102",
        help="Market data service base URL.",
    )
    parser.add_argument(
        "--cache-path",
        default="data/cache/trend",
        help="Dataset cache output directory.",
    )
    parser.add_argument(
        "--artifact-path",
        default="data/artifacts",
        help="Dataset artifact base directory.",
    )
    parser.add_argument(
        "--market-data-path",
        default="data/market-data",
        help="Path for parquet candle storage.",
    )
    parser.add_argument(
        "--split",
        choices=[split.value for split in DatasetSplit],
        default=DatasetSplit.TRAIN.value,
        help="Dataset split name for cached output.",
    )
    parser.add_argument(
        "--lookback",
        type=int,
        default=None,
        help="Optional maximum number of rows to cache.",
    )
    parser.add_argument(
        "--no-parquet",
        action="store_true",
        help="Skip writing parquet candles to disk.",
    )
    args = parser.parse_args(argv)
    return DownloadConfig(
        base_url=args.base_url,
        symbol=args.symbol,
        timeframe=args.interval,
        start=_parse_datetime(args.start),
        end=_parse_datetime(args.end),
        cache_path=Path(args.cache_path),
        artifact_path=Path(args.artifact_path),
        market_data_path=Path(args.market_data_path),
        split=DatasetSplit(args.split),
        lookback=args.lookback,
        store_parquet=not args.no_parquet,
    )


def main(argv: Sequence[str] | None = None) -> None:
    config = _parse_args(argv)
    asyncio.run(_run(config))


if __name__ == "__main__":
    main()
