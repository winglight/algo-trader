#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config import load_project_env
from ati_shared_sdk.common.ib_gateway import IBGatewaySettings
from src.ib.client import IBAsyncClient


def parse_filters(values: list[str]) -> list[dict[str, Any]]:
    filters: list[dict[str, Any]] = []
    for item in values:
        if "=" not in item:
            continue
        key, value = item.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key or not value:
            continue
        try:
            parsed_value: Any = float(value) if "." in value else int(value)
        except ValueError:
            parsed_value = value
        filters.append({"tag": key, "value": parsed_value})
    return filters


async def main() -> None:
    parser = argparse.ArgumentParser(description="Debug IB screener scan results.")
    parser.add_argument("--instrument", required=True)
    parser.add_argument("--location", required=True)
    parser.add_argument("--scan-code", required=True)
    parser.add_argument("--rows", type=int, default=5)
    parser.add_argument("--filter", action="append", default=[])
    parser.add_argument("--stream-seconds", type=float, default=10.0)
    args = parser.parse_args()

    load_project_env()
    settings = IBGatewaySettings.from_env()

    payload = {
        "instrument": args.instrument,
        "location_code": args.location,
        "scan_code": args.scan_code,
        "number_of_rows": args.rows,
    }
    tag_filters = parse_filters(args.filter)

    client = IBAsyncClient(settings)
    try:
        results = await client.request_scanner_data(
            payload,
            tag_filters=tag_filters,
            stream_seconds=args.stream_seconds,
        )
    finally:
        await client.disconnect()

    print(f"results={len(results)}")
    if results:
        print("sample=", results[0])


if __name__ == "__main__":
    asyncio.run(main())
