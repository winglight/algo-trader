#!/usr/bin/env python
"""Debug screener scan execution with real IB scanner requests."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from typing import Any

from src.database import DatabaseSettings, create_async_engine, create_session_factory
from src.ib import IBAsyncClient, IBGatewaySettings
from src.strategy.repository import StrategyRepository
from src.strategy.screener_service import _split_scanner_profile


async def _load_profile(strategy_id: int) -> dict[str, Any]:
    settings = DatabaseSettings.from_env()
    engine = create_async_engine(settings)
    session_factory = create_session_factory(engine)
    repo = StrategyRepository(session_factory, settings.retry_policy)
    try:
        record = await repo.get_record(strategy_id)
    finally:
        await engine.dispose()
    if record is None or not record.screener_profile:
        raise RuntimeError(f"Screener profile not found for strategy {strategy_id}")
    return dict(record.screener_profile)


async def _run_scan(profile: dict[str, Any]) -> None:
    settings = IBGatewaySettings.from_env()
    client = IBAsyncClient(settings)
    payload, tag_filters = _split_scanner_profile(profile)
    logging.info(
        "Scanner payload | instrument=%s location=%s scan_code=%s rows=%s filters=%s",
        payload.get("instrument"),
        payload.get("location_code") or payload.get("locationCode"),
        payload.get("scan_code") or payload.get("scanCode"),
        payload.get("number_of_rows") or payload.get("numberOfRows"),
        len(tag_filters),
    )
    try:
        results = await client.request_scanner_data(payload, tag_filters=tag_filters)
    finally:
        await client.disconnect()
    logging.info("Scanner results count=%s", len(results))
    for idx, entry in enumerate(results[:10], start=1):
        logging.info("Result %s | %s", idx, entry)


async def main() -> None:
    parser = argparse.ArgumentParser(description="Debug IB screener scan")
    parser.add_argument("--strategy-id", type=int, help="Strategy id to load screener profile")
    parser.add_argument(
        "--profile-json",
        type=str,
        help="JSON string or file path with screener profile",
    )
    args = parser.parse_args()

    if not args.strategy_id and not args.profile_json:
        raise SystemExit("Provide --strategy-id or --profile-json")

    if args.profile_json:
        try:
            with open(args.profile_json, "r", encoding="utf-8") as handle:
                profile = json.load(handle)
        except FileNotFoundError:
            profile = json.loads(args.profile_json)
    else:
        profile = await _load_profile(args.strategy_id)

    await _run_scan(profile)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(main())
