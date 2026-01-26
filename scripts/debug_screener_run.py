#!/usr/bin/env python
"""Trigger a screener run and fetch result details for validation."""

from __future__ import annotations

import argparse
import asyncio
import logging

import httpx


async def run(strategy_id: int, base_url: str) -> None:
    async with httpx.AsyncClient(base_url=base_url, timeout=30.0) as client:
        resp = await client.post(f"/strategies/{strategy_id}/run")
        resp.raise_for_status()
        payload = resp.json()
        run = payload.get("run") or {}
        run_id = run.get("run_id")
        logging.warning("Run response | run_id=%s payload=%s", run_id, run)
        if not run_id:
            return
        detail = await client.get(f"/strategies/{strategy_id}/screener/results/{run_id}")
        detail.raise_for_status()
        result = detail.json().get("result") or {}
        symbols = result.get("symbols") or []
        logging.warning(
            "Run detail | run_id=%s symbols=%s trading_date=%s",
            run_id,
            len(symbols),
            result.get("trading_date"),
        )
        if symbols:
            logging.warning("Sample symbol | %s", symbols[0])


def main() -> None:
    parser = argparse.ArgumentParser(description="Trigger screener run and fetch results.")
    parser.add_argument("--strategy-id", type=int, required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:8104")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(run(args.strategy_id, args.base_url))


if __name__ == "__main__":
    main()
